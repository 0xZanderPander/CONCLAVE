"""Provider call journal: every provider attempt is written before it can leave and completed
with its outcome, so a caller can account for each model call its reviews made -- including one
whose process died mid-request (started, no outcome). Conclave calls nobody for this."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from conclave.api.app import create_app
from conclave.config import Settings
from conclave.domain.enums import ReviewerSlot, ReviewerType, ReviewStage, ReviewState
from conclave.fixtures import load_request_fixture
from conclave.ledger.repository import LedgerConflictError
from conclave.orchestration.call_journal import LedgerProviderCallJournal
from conclave.orchestration.service import ReviewOrchestrator
from conclave.orchestration.state_machine import provider_calls_closed
from conclave.plans.models import ProviderPolicy
from conclave.reviewers.anthropic import AnthropicMessagesProvider
from conclave.reviewers.development import DevelopmentReviewerProvider
from conclave.reviewers.gemini import GeminiInteractionsProvider
from conclave.reviewers.openai import OpenAIResponsesProvider
from conclave.reviewers.prompts import REVIEWER_A_PROMPT_VERSION, REVIEWER_A_ROLE_VERSION
from conclave.reviewers.runtime import (
    PermanentReviewerProviderError,
    ProviderAttempt,
    ProviderAttemptLimitError,
    ProviderCallsClosedError,
    ProviderRegistryRuntime,
    ReviewCall,
    ReviewerProviderExhaustedError,
)
from conclave.reviewers.vercel_gateway import VercelGatewayProvider
from tests.helpers import create_test_engine


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _call(
    provider: str = "openai", model: str = "gpt-test", session_id: str = "rs_journal", **policy
) -> ReviewCall:
    defaults = {
        "max_attempts": 2,
        "max_output_tokens": 100,
        "max_input_characters": 200_000,
        "max_cost_usd": 1.0,
        "input_cost_per_million_usd": 1.0,
        "output_cost_per_million_usd": 1.0,
    }
    defaults.update(policy)
    return ReviewCall(
        session_id=session_id,
        snapshot_hash="sha256:test",
        slot=ReviewerSlot.A,
        stage=ReviewStage.INDEPENDENT,
        round=1,
        reviewer_type=ReviewerType.MODEL,
        provider=provider,
        model=model,
        role_version=REVIEWER_A_ROLE_VERSION,
        prompt_version=REVIEWER_A_PROMPT_VERSION,
        schema_version="assessment-v1",
        snapshot={
            "sections": {"goal": {"primary_conversion": "purchase"}},
            "quality": {"tracking_health": "healthy", "optimization_eligible": True},
        },
        requested_at=datetime.now(UTC),
        provider_policy=ProviderPolicy(**defaults),
    )


class Journal:
    def __init__(self, fail_start: bool = False, fail_finish: bool = False) -> None:
        self.events: list[tuple] = []
        self.fail_start, self.fail_finish = fail_start, fail_finish

    def started(self, call: ReviewCall, *, max_attempt_number: int) -> int:
        self.events.append(("started", call.attempt_number))
        if self.fail_start:
            raise RuntimeError("ledger down")
        return call.attempt_number

    def finished(self, call: ReviewCall, attempt: ProviderAttempt) -> None:
        self.events.append(
            (
                "finished",
                attempt.attempt_number,
                attempt.status,
                attempt.http_status,
                attempt.request_sent,
                attempt.provider_response_id,
            )
        )
        if self.fail_finish:
            raise RuntimeError("ledger down")


class Recording:
    def __init__(self, inner) -> None:
        self.inner, self.invocations, self.numbers = inner, 0, []

    def invoke(self, call: ReviewCall):
        self.invocations += 1
        self.numbers.append(call.attempt_number)
        return self.inner.invoke(call)


def _openai(handler) -> OpenAIResponsesProvider:
    return OpenAIResponsesProvider(
        api_key="k",
        base_url="https://gw.test/v1",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _runtime(provider, journal, name: str = "openai") -> ProviderRegistryRuntime:
    runtime = ProviderRegistryRuntime({name: provider}, max_attempts=2)
    runtime.attach_call_journal(journal)
    return runtime


# ------------------------------------------------------------------ the runtime hook


def test_each_attempt_is_journaled_before_the_provider_is_reached_and_after():
    journal = Journal()
    provider = Recording(DevelopmentReviewerProvider())
    execution = _runtime(provider, journal).review(_call())
    assert provider.invocations == 1 and len(execution.attempts) == 1
    assert journal.events[0] == ("started", 1)
    assert journal.events[1][:5] == ("finished", 1, "succeeded", None, True)


def test_no_journal_entry_no_call():
    """If the attempt cannot be journaled, it is not made."""
    provider = Recording(DevelopmentReviewerProvider())
    with pytest.raises(RuntimeError, match="ledger down"):
        _runtime(provider, Journal(fail_start=True)).review(_call())
    assert provider.invocations == 0


def test_an_outcome_that_cannot_be_journaled_does_not_undo_the_review():
    journal = Journal(fail_finish=True)
    execution = _runtime(Recording(DevelopmentReviewerProvider()), journal).review(_call())
    assert execution.attempts[0].status == "succeeded"


def test_an_error_answer_carries_its_http_status_and_a_retry_is_journaled_too():
    answers = iter(
        [httpx.Response(429, json={"error": {}}), httpx.Response(403, json={"error": {}})]
    )
    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(_openai(lambda r: next(answers)), journal).review(_call())
    assert [e[:5] for e in journal.events] == [
        ("started", 1),
        ("finished", 1, "retryable_failure", 429, True),
        ("started", 2),
        ("finished", 2, "permanent_failure", 403, True),
    ]


def test_a_request_refused_before_it_left_says_so():
    journal = Journal()
    sent = []
    provider = _openai(lambda r: sent.append(r) or httpx.Response(500))
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(provider, journal).review(_call(max_cost_usd=0.000001))  # preflight ceiling
    assert sent == []
    assert journal.events[1][:5] == ("finished", 1, "budget_exceeded", None, False)
    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(provider, journal).review(_call(max_input_characters=10))  # input ceiling
    assert sent == []
    assert journal.events[1][:5] == ("finished", 1, "budget_exceeded", None, False)
    journal = Journal()
    gateway = VercelGatewayProvider(
        api_key="k",
        base_url="https://gw.test/v1",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(500))
        ),
    )
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(gateway, journal, "vercel_gateway").review(
            _call(provider="vercel_gateway", model="no-vendor-prefix")
        )
    assert sent == [] and journal.events[1][3:5] == (None, False)


def test_a_lost_answer_is_neither_sent_nor_unsent():
    """A timeout: the request may have been processed. Nothing is claimed either way."""

    def timeout(request):
        raise httpx.ReadTimeout("slow")

    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(_openai(timeout), journal).review(_call(max_attempts=1))
    assert journal.events[1][:5] == ("finished", 1, "retryable_failure", None, None)


# ------------------------------------------------------------------ the ledger and the API


@pytest.mark.anyio
async def test_a_reviews_calls_are_readable_by_its_caller():
    engine = create_test_engine()
    app = create_app(
        settings=Settings(database_url="sqlite+pysqlite://"),
        engine=engine,
        seed_design_fixtures=True,
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/reviews", json=load_request_fixture())
            session_id = created.json()["review_session_id"]
            empty = await client.get(f"/reviews/{session_id}/provider-calls")
            assert empty.status_code == 200 and empty.json()["calls"] == []
            assert empty.json()["calls_closed"] is False
            await client.post(f"/reviews/{session_id}/run-auto")
            listed = await client.get(f"/reviews/{session_id}/provider-calls")
            missing = await client.get("/reviews/rs_nope/provider-calls")
        body = listed.json()
        assert listed.status_code == 200 and body["state"] == "result_returned"
        assert body["calls_closed"] is True
        assert len(body["calls"]) >= 1
        call = body["calls"][0]
        assert (call["slot"], call["stage"], call["round"], call["attempt_number"]) == (
            "A",
            "independent",
            1,
            1,
        )
        assert (call["status"], call["request_sent"], call["http_status"]) == (
            "succeeded",
            True,
            None,
        )
        assert call["started_at"] <= call["completed_at"]
        assert missing.status_code == 404
    finally:
        engine.dispose()


def test_the_orchestrator_journals_every_registry_runtime(tmp_path):
    engine = create_test_engine()
    app = create_app(
        settings=Settings(database_url="sqlite+pysqlite://"),
        engine=engine,
        seed_design_fixtures=True,
    )
    repository = app.state.repository
    runtime = ProviderRegistryRuntime({"openai": DevelopmentReviewerProvider()})
    ReviewOrchestrator(repository, runtime)
    assert runtime._journal is not None
    engine.dispose()


def test_an_outcome_is_set_once():
    engine = create_test_engine()
    app = create_app(
        settings=Settings(database_url="sqlite+pysqlite://"),
        engine=engine,
        seed_design_fixtures=True,
    )
    repository = app.state.repository
    session_id = app.state.intake.accept(load_request_fixture()).session_id
    when = datetime.now(UTC)
    kwargs = {"session_id": session_id, "slot": "A", "stage": "independent", "round_number": 1}
    with pytest.raises(LookupError):
        repository.finish_provider_call(**kwargs, attempt=_attempt(1, "succeeded", when))
    start = {"provider": "openai", "model": "m", "started_at": when, "max_attempt_number": 3}
    assert repository.start_provider_call(**kwargs, attempt_number=1, **start) == 1
    [started] = repository.list_provider_calls(session_id)
    assert started.completed_at is None and started.status is None
    repository.finish_provider_call(**kwargs, attempt=_attempt(1, "succeeded", when))
    repository.finish_provider_call(**kwargs, attempt=_attempt(1, "succeeded", when))
    with pytest.raises(LedgerConflictError):
        repository.finish_provider_call(**kwargs, attempt=_attempt(1, "permanent_failure", when))
    [done] = repository.list_provider_calls(session_id)
    assert (done.status, done.provider_response_id, done.request_sent) == (
        "succeeded",
        "gen_1",
        True,
    )
    engine.dispose()


def _attempt(number: int, status: str, when: datetime) -> ProviderAttempt:
    return ProviderAttempt(
        attempt_number=number,
        status=status,
        started_at=when,
        completed_at=when,
        latency_ms=1,
        provider_response_id="gen_1",
        request_sent=True,
    )


@pytest.mark.anyio
async def test_only_the_reviews_own_caller_reads_its_calls():
    engine = create_test_engine()
    credentials = {
        "fixture-caller": {"token": "fixture-secret", "scopes": ["reviews:submit", "reviews:read"]},
        "other-caller": {"token": "other-secret", "scopes": ["reviews:read"]},
        "submit-only": {"token": "submit-secret", "scopes": ["reviews:submit"]},
    }
    app = create_app(
        settings=Settings(
            environment="test",
            database_url="sqlite+pysqlite://",
            caller_auth_mode="static_bearer",
            caller_credentials_json=json.dumps(credentials),
        ),
        engine=engine,
        seed_design_fixtures=True,
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            document = load_request_fixture()
            document["caller"]["caller_id"] = "fixture-caller"
            owner = {"Authorization": "Bearer fixture-secret"}
            created = await client.post("/reviews", json=document, headers=owner)
            path = f"/reviews/{created.json()['review_session_id']}/provider-calls"
            assert (await client.get(path)).status_code == 401
            other = await client.get(path, headers={"Authorization": "Bearer other-secret"})
            no_scope = await client.get(path, headers={"Authorization": "Bearer submit-secret"})
            assert (other.status_code, no_scope.status_code) == (403, 403)
            assert (await client.get(path, headers=owner)).status_code == 200
    finally:
        engine.dispose()


# ------------------------------------------------------------------ the spend fence


def _ledger_app():
    engine = create_test_engine()
    app = create_app(
        settings=Settings(database_url="sqlite+pysqlite://"),
        engine=engine,
        seed_design_fixtures=True,
    )
    session_id = app.state.intake.accept(load_request_fixture()).session_id
    return engine, app.state.repository, session_id


def _ledger_runtime(repository, provider, max_attempts: int = 3) -> ProviderRegistryRuntime:
    runtime = ProviderRegistryRuntime({"openai": provider}, max_attempts=max_attempts)
    runtime.attach_call_journal(LedgerProviderCallJournal(repository))
    return runtime


def _rows(repository, session_id) -> list[tuple]:
    return [
        (row.attempt_number, row.status, row.request_sent)
        for row in sorted(
            repository.list_provider_calls(session_id), key=lambda row: row.attempt_number
        )
    ]


def test_a_resumed_call_never_reuses_a_journaled_attempt():
    """A process died inside attempt 1 (started, no outcome; the invocation still pending).
    The resumed runner asks for attempt 1 again: it is journaled and sent as attempt 2, and the
    first row -- a call that may have been billed -- stays."""
    engine, repository, session_id = _ledger_app()
    kwargs = {"session_id": session_id, "slot": "A", "stage": "independent", "round_number": 1}
    repository.start_provider_call(
        **kwargs,
        attempt_number=1,
        max_attempt_number=3,
        provider="openai",
        model="gpt-test",
        started_at=datetime.now(UTC),
    )
    provider = Recording(DevelopmentReviewerProvider())
    execution = _ledger_runtime(repository, provider).review(
        _call(session_id=session_id, max_attempts=3)
    )
    assert provider.numbers == [2]  # the provider sees the journaled number too
    assert provider.invocations == 1
    assert [a.attempt_number for a in execution.attempts] == [2]
    assert _rows(repository, session_id) == [(1, None, None), (2, "succeeded", True)]
    engine.dispose()


def test_the_attempt_limit_holds_across_restarts():
    engine, repository, session_id = _ledger_app()
    kwargs = {"session_id": session_id, "slot": "A", "stage": "independent", "round_number": 1}
    for number in (1, 2):
        repository.start_provider_call(
            **kwargs,
            attempt_number=number,
            max_attempt_number=2,
            provider="openai",
            model="gpt-test",
            started_at=datetime.now(UTC),
        )
    provider = Recording(DevelopmentReviewerProvider())
    with pytest.raises(ReviewerProviderExhaustedError, match="no provider attempts left"):
        _ledger_runtime(repository, provider).review(_call(session_id=session_id))
    with pytest.raises(ProviderAttemptLimitError):
        repository.start_provider_call(
            **kwargs,
            attempt_number=1,
            max_attempt_number=2,
            provider="openai",
            model="gpt-test",
            started_at=datetime.now(UTC),
        )
    assert provider.invocations == 0 and len(_rows(repository, session_id)) == 2
    engine.dispose()


def test_no_call_starts_once_the_review_makes_no_more():
    """A runner still retrying after another runner closed the review: the retry is refused
    before the network and nothing is journaled, so the closed journal stays complete."""
    engine, repository, session_id = _ledger_app()
    repository.transition_session(session_id, ReviewState.CANCELLED)
    provider = Recording(DevelopmentReviewerProvider())
    with pytest.raises(ProviderCallsClosedError):
        _ledger_runtime(repository, provider).review(_call(session_id=session_id))
    assert provider.invocations == 0 and _rows(repository, session_id) == []
    engine.dispose()


def test_the_states_that_make_no_more_calls():
    closed = {state for state in ReviewState if provider_calls_closed(state)}
    assert closed == {
        ReviewState.AUTO_RESOLVED,
        ReviewState.CALLER_DECISION_REQUIRED,
        ReviewState.RESULT_RETURNED,
        ReviewState.FEEDBACK_PENDING,
        ReviewState.EVALUATED,
        ReviewState.INVALID_REQUEST,
        ReviewState.STALE_OR_INELIGIBLE_EVIDENCE,
        ReviewState.REVIEWER_A_FAILED,
        ReviewState.REVIEWER_B_FAILED,
        ReviewState.REVIEWER_C_FAILED,
        ReviewState.AWAITING_EVIDENCE,
        ReviewState.RESULT_DELIVERY_FAILED,
        ReviewState.CANCELLED,
    }
    assert not provider_calls_closed(ReviewState.CROSS_REVIEW_FAILED)  # recoverable


# ------------------------------------------------------------------ send certainty


def _adapter(kind: str, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    if kind == "anthropic":
        return AnthropicMessagesProvider(api_key="k", base_url="https://a.test/v1", client=client)
    if kind == "google":
        return GeminiInteractionsProvider(api_key="k", base_url="https://g.test/v1", client=client)
    return OpenAIResponsesProvider(api_key="k", base_url="https://o.test/v1", client=client)


@pytest.mark.parametrize("kind", ["anthropic", "google", "openai"])
def test_every_adapter_says_whether_a_request_left(kind):
    sent = []
    journal = Journal()
    refuses = _adapter(kind, lambda r: sent.append(r) or httpx.Response(500))
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(refuses, journal, kind).review(
            _call(provider=kind, max_input_characters=10, max_attempts=1)
        )
    assert sent == [] and journal.events[1][2:5] == ("budget_exceeded", None, False)
    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(_adapter(kind, lambda r: httpx.Response(403, json={})), journal, kind).review(
            _call(provider=kind, max_attempts=1)
        )
    assert journal.events[1][2:5] == ("permanent_failure", 403, True)


def test_an_unfinished_response_with_a_generation_was_sent():
    def incomplete(request):
        return httpx.Response(200, json={"id": "gen_paid", "status": "incomplete"})

    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(_openai(incomplete), journal).review(_call(max_attempts=1))
    assert journal.events[1][2:6] == ("permanent_failure", None, True, "gen_paid")


def test_an_answer_proves_the_request_left_even_if_an_adapter_forgets_to_say():
    class Forgetful:
        def invoke(self, call):
            raise PermanentReviewerProviderError("bad", provider_response_id="gen_9")

    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(Forgetful(), journal).review(_call(max_attempts=1))
    assert journal.events[1][4:6] == (True, "gen_9")


_NO_OUTPUT = {
    "openai": {"id": "gen_known_bill", "status": "completed", "output": []},
    "anthropic": {
        "id": "gen_known_bill",
        "type": "message",
        "stop_reason": "end_turn",
        "content": [],
    },
    "google": {"id": "gen_known_bill", "status": "completed", "steps": []},
}


@pytest.mark.parametrize("kind", ["anthropic", "google", "openai"])
def test_a_completed_answer_without_output_keeps_its_generation(kind):
    """Codex P2 at 96f4905: a billed response that carried no usable output (or a refusal)
    still names its generation, so the caller can cost it."""
    journal = Journal()
    answer = _NO_OUTPUT[kind]
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(_adapter(kind, lambda r: httpx.Response(200, json=answer)), journal, kind).review(
            _call(provider=kind, max_attempts=1)
        )
    assert journal.events[1][2:6] == ("permanent_failure", None, True, "gen_known_bill")


def test_a_refusal_keeps_its_generation():
    refusal = {
        "id": "gen_known_bill",
        "status": "completed",
        "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
    }
    journal = Journal()
    with pytest.raises(ReviewerProviderExhaustedError):
        _runtime(_openai(lambda r: httpx.Response(200, json=refusal)), journal).review(
            _call(max_attempts=1)
        )
    assert journal.events[1][2:6] == ("permanent_failure", None, True, "gen_known_bill")
