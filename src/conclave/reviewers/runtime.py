"""Reviewer runtime: the engine side of a model call.

Domain output models live in packs. Chimera's models and the generic claim
primitives are re-exported here so existing imports keep working.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from conclave.domain.enums import ReviewerSlot, ReviewerType, ReviewStage
from conclave.packs.chimera.models import (
    Assessment,
    AssessmentV2ProviderOutput,
    CrossReviewResponse,
    CrossReviewV1ProviderOutput,
    ExperimentDefinition,
    RecommendedAction,
    ReviewerCJudgment,
    ReviewerCJudgmentV2ProviderOutput,
)
from conclave.packs.claims import (
    AssessmentClaim,
    PeerClaimReview,
    assign_assessment_claim_ids,
)
from conclave.plans.models import ProviderPolicy

if TYPE_CHECKING:
    from conclave.packs.registry import PackRegistry

__all__ = [
    "Assessment",
    "AssessmentClaim",
    "AssessmentV2ProviderOutput",
    "CrossReviewResponse",
    "CrossReviewV1ProviderOutput",
    "ExperimentDefinition",
    "FakeReviewerRuntime",
    "PeerAssessment",
    "PeerClaimReview",
    "PeerCrossReviewResponse",
    "PermanentReviewerProviderError",
    "ProviderAttempt",
    "ProviderAttemptGuard",
    "ProviderAttemptLimitError",
    "ProviderCallJournal",
    "ProviderCallsClosedError",
    "ProviderCallResult",
    "ProviderRegistryRuntime",
    "ProviderUsage",
    "RecommendedAction",
    "RetryableReviewerProviderError",
    "ReviewCall",
    "ReviewOutput",
    "ReviewerBudgetExceededError",
    "ReviewerCJudgment",
    "ReviewerCJudgmentV2ProviderOutput",
    "ReviewerExecution",
    "ReviewerProvider",
    "ReviewerProviderError",
    "ReviewerProviderExhaustedError",
    "ReviewerRuntime",
    "UnknownReviewerProviderError",
    "assign_assessment_claim_ids",
]


ReviewOutput = Any
"""Any pack-defined reviewer output (assessment, cross-review response or judgment).

Typed ``Any`` rather than ``BaseModel`` so pydantic carries the pack's concrete
model through ``ProviderCallResult`` and ``ReviewerExecution`` instead of
coercing it to a bare ``BaseModel``."""


logger = logging.getLogger(__name__)


class PeerAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slot: ReviewerSlot
    stage: ReviewStage
    round: int = Field(ge=1)
    assessment: Any


class PeerCrossReviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slot: ReviewerSlot
    stage: Literal[ReviewStage.CROSS_REVIEW] = ReviewStage.CROSS_REVIEW
    round: int = Field(default=2, ge=1)
    response: Any


class ReviewCall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str
    snapshot_hash: str
    slot: ReviewerSlot
    stage: ReviewStage
    round: int = Field(ge=1)
    reviewer_type: ReviewerType
    provider: str
    model: str
    role_version: str
    prompt_version: str
    schema_version: str
    snapshot: dict[str, Any]
    prior_claims: tuple[str | AssessmentClaim, ...] = ()
    own_assessment: PeerAssessment | None = None
    peer_assessments: tuple[PeerAssessment, ...] = ()
    cross_review_responses: tuple[PeerCrossReviewResponse, ...] = ()
    comparison_history: tuple[dict[str, Any], ...] = ()
    requested_at: datetime
    provider_policy: ProviderPolicy = Field(default_factory=ProviderPolicy)
    attempt_number: int = Field(default=1, ge=1)
    task_pack_ref: str | None = None
    """Pack the session runs under. Set by the orchestrator; resolved from the
    snapshot (then the registry default) for hand-built legacy calls."""
    rejected_answer_reason: str | None = None
    """Set only on a second try after the provider's previous answer to this call was refused:
    why it was refused, so the provider can correct it."""


class ReviewerRuntime(Protocol):
    def review(self, call: ReviewCall) -> "ReviewerExecution":
        """Return one structured output and safe provider telemetry."""


class ProviderUsage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0, ge=0)
    pricing_version: str | None = None


class ProviderCallResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    output: ReviewOutput | Mapping[str, Any] | str  # str: an answer that was not JSON
    provider_request_id: str | None = None
    provider_response_id: str | None = None
    finish_status: str | None = None
    usage: ProviderUsage = Field(default_factory=ProviderUsage)


class ProviderAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_number: int = Field(ge=1)
    status: Literal[
        "succeeded",
        "retryable_failure",
        "permanent_failure",
        "invalid_output",
        "budget_exceeded",
    ]
    started_at: datetime
    completed_at: datetime
    latency_ms: int = Field(ge=0)
    provider_request_id: str | None = None
    provider_response_id: str | None = None
    finish_status: str | None = None
    usage: ProviderUsage = Field(default_factory=ProviderUsage)
    error_type: str | None = None
    error_message: str | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    request_sent: bool | None = None


class ReviewerExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    output: ReviewOutput
    attempts: tuple[ProviderAttempt, ...] = ()
    raw_output: Any = None
    """What the provider returned, before parsing (kept if Conclave then refuses the output)."""


class ReviewerProvider(Protocol):
    def invoke(
        self,
        call: ReviewCall,
    ) -> ProviderCallResult | ReviewOutput | Mapping[str, Any]:
        """Return a structured response without changing external state."""


class ProviderAttemptGuard(Protocol):
    def before_provider_attempt(self, call: ReviewCall) -> None:
        """Authorize one provider attempt before network access."""

    def after_provider_attempt(
        self,
        call: ReviewCall,
        attempt: ProviderAttempt,
    ) -> None:
        """Account for one provider attempt before its result is returned."""


class ProviderCallJournal(Protocol):
    """A durable record of every provider attempt: written before the request can leave
    (``started`` -- an error stops the attempt before any network access) and completed with its
    outcome (``finished`` -- best effort; an attempt with no outcome stays visible as started).
    Lets an authorized caller account for every call its review made, including one whose
    process died mid-request.

    ``started`` allocates the attempt's number durably -- the next one after every attempt ever
    journaled for this reviewer call, so a resumed or concurrent runner never reuses one -- and
    returns it. It refuses (``ProviderAttemptLimitError``) when that number would pass
    ``max_attempt_number``, and (``ProviderCallsClosedError``) once the review session can make no
    more provider calls: nothing is journaled and nothing is sent."""

    def started(self, call: ReviewCall, *, max_attempt_number: int) -> int: ...

    def finished(self, call: ReviewCall, attempt: ProviderAttempt) -> None: ...


class ProviderCallsClosedError(RuntimeError):
    """The review session is in a state that makes no more provider calls: none is started."""


class ProviderAttemptLimitError(RuntimeError):
    """Every provider attempt this reviewer call may make was already journaled (across
    restarts): none more is started."""


class UnknownReviewerProviderError(LookupError):
    pass


class ReviewerProviderExhaustedError(RuntimeError):
    def __init__(self, message: str, attempts: tuple[ProviderAttempt, ...]) -> None:
        super().__init__(message)
        self.attempts = attempts


class ReviewerOutputRejectedError(ReviewerProviderExhaustedError):
    """The provider answered, but its output failed the reviewer contract. Carries what it
    returned and why it was refused, so the orchestrator can keep it and, where the pack allows,
    ask once more within the call's attempts."""

    def __init__(
        self,
        message: str,
        attempts: tuple[ProviderAttempt, ...],
        *,
        output: Any,
        reason: str,
    ) -> None:
        super().__init__(message, attempts)
        self.output = output
        self.reason = reason


class ReviewerProviderError(RuntimeError):
    error_type = "provider_error"
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        provider_request_id: str | None = None,
        provider_response_id: str | None = None,
        http_status: int | None = None,
        request_sent: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.provider_request_id = provider_request_id
        self.provider_response_id = provider_response_id
        # What the adapter knows about the network: the provider's HTTP error status when it
        # answered with one, and False when the request was refused before it left (input or
        # cost ceiling, malformed call). None = not known (e.g. a timeout).
        self.http_status = http_status
        self.request_sent = request_sent


class RetryableReviewerProviderError(ReviewerProviderError):
    error_type = "retryable_provider_error"
    retryable = True


class PermanentReviewerProviderError(ReviewerProviderError):
    error_type = "permanent_provider_error"


class ReviewerBudgetExceededError(PermanentReviewerProviderError):
    error_type = "budget_exceeded"


class ProviderRegistryRuntime:
    """Routes reviewer calls through replaceable, contract-checked providers."""

    def __init__(
        self,
        providers: Mapping[str, ReviewerProvider],
        *,
        max_attempts: int = 3,
        attempt_guard: ProviderAttemptGuard | None = None,
        packs: "PackRegistry | None" = None,
    ) -> None:
        if max_attempts <= 0:
            raise ValueError("max_attempts must be positive")
        self._providers = dict(providers)
        self._max_attempts = max_attempts
        self._attempt_guard = attempt_guard
        self._packs = packs
        self._journal: ProviderCallJournal | None = None

    def attach_call_journal(self, journal: ProviderCallJournal) -> None:
        self._journal = journal

    def _journal_finished(self, call: ReviewCall, attempt: ProviderAttempt) -> None:
        if self._journal is None:
            return
        try:
            self._journal.finished(call, attempt)
        except Exception:  # the attempt stays visible as started
            logger.exception("provider call journal: could not record an outcome")

    def close(self) -> None:
        seen: set[int] = set()
        for provider in self._providers.values():
            identity = id(provider)
            if identity in seen:
                continue
            seen.add(identity)
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    def _pack_registry(self) -> "PackRegistry":
        if self._packs is None:
            from conclave.packs.registry import default_pack_registry

            self._packs = default_pack_registry()
        return self._packs

    def review(self, call: ReviewCall) -> ReviewerExecution:
        try:
            provider = self._providers[call.provider]
        except KeyError as exc:
            raise UnknownReviewerProviderError(
                f"reviewer provider {call.provider!r} is not registered"
            ) from exc
        pack = self._pack_registry().for_call(call)
        maximum_attempts = min(self._max_attempts, call.provider_policy.max_attempts)
        attempts: list[ProviderAttempt] = []
        attempt = call.attempt_number
        # The attempts this run may make: the call's limit counted from the attempt the caller
        # starts at (an operator recovery starts later). Held durably by the journal, so a crash
        # inside an attempt uses it up rather than granting it again.
        last_attempt = call.attempt_number + maximum_attempts - 1
        lifetime = call.provider_policy.max_lifetime_attempts
        if lifetime is not None:
            # A ceiling over the whole session: a recovery opens no new window past it.
            last_attempt = min(last_attempt, lifetime)
        attempts_used = 0
        while True:
            if attempt > last_attempt:
                raise ReviewerProviderExhaustedError(
                    f"reviewer provider {call.provider!r} has no provider attempts left",
                    tuple(attempts),
                )
            attempt_call = call.model_copy(update={"attempt_number": attempt})
            if self._attempt_guard is not None:
                self._attempt_guard.before_provider_attempt(attempt_call)
            if self._journal is not None:
                # Before any network access. The journal numbers the attempt durably (a crashed
                # or concurrent runner's attempts are never reused) and refuses one past
                # ``last_attempt``.
                try:
                    attempt = self._journal.started(attempt_call, max_attempt_number=last_attempt)
                except ProviderAttemptLimitError as exc:
                    raise ReviewerProviderExhaustedError(
                        f"reviewer provider {call.provider!r} has no provider attempts left",
                        tuple(attempts),
                    ) from exc
                attempt_call = call.model_copy(update={"attempt_number": attempt})
            attempts_used += 1
            started_at = datetime.now(UTC)
            started_clock = monotonic()
            result: ProviderCallResult | None = None
            try:
                response = provider.invoke(attempt_call)
                result = (
                    response
                    if isinstance(response, ProviderCallResult)
                    else ProviderCallResult(output=response)
                )
                output = pack.parse_output(call.stage, call.schema_version, result.output)
                completed_at = datetime.now(UTC)
                latency_ms = max(
                    int((monotonic() - started_clock) * 1000),
                    0,
                )
                if result.usage.cost_usd > call.provider_policy.max_cost_usd:
                    failed_attempt = ProviderAttempt(
                        attempt_number=attempt,
                        status="budget_exceeded",
                        started_at=started_at,
                        completed_at=completed_at,
                        latency_ms=latency_ms,
                        provider_request_id=result.provider_request_id,
                        provider_response_id=result.provider_response_id,
                        finish_status=result.finish_status,
                        usage=result.usage,
                        error_type="budget_exceeded",
                        error_message="provider response exceeded the approved cost ceiling",
                        request_sent=True,
                    )
                    if self._attempt_guard is not None:
                        self._attempt_guard.after_provider_attempt(
                            attempt_call,
                            failed_attempt,
                        )
                    self._journal_finished(attempt_call, failed_attempt)
                    attempts.append(failed_attempt)
                    raise ReviewerProviderExhaustedError(
                        f"reviewer provider {call.provider!r} exceeded its cost ceiling",
                        tuple(attempts),
                    )
                succeeded_attempt = ProviderAttempt(
                    attempt_number=attempt,
                    status="succeeded",
                    started_at=started_at,
                    completed_at=completed_at,
                    latency_ms=latency_ms,
                    provider_request_id=result.provider_request_id,
                    provider_response_id=result.provider_response_id,
                    finish_status=result.finish_status,
                    usage=result.usage,
                    request_sent=True,
                )
                if self._attempt_guard is not None:
                    self._attempt_guard.after_provider_attempt(
                        attempt_call,
                        succeeded_attempt,
                    )
                self._journal_finished(attempt_call, succeeded_attempt)
                attempts.append(succeeded_attempt)
                return ReviewerExecution(
                    output=output, attempts=tuple(attempts), raw_output=result.output
                )
            except ReviewerProviderExhaustedError:
                raise
            except ReviewerProviderError as exc:
                completed_at = datetime.now(UTC)
                failed_attempt = ProviderAttempt(
                    attempt_number=attempt,
                    status=(
                        "budget_exceeded"
                        if isinstance(exc, ReviewerBudgetExceededError)
                        else ("retryable_failure" if exc.retryable else "permanent_failure")
                    ),
                    started_at=started_at,
                    completed_at=completed_at,
                    latency_ms=max(int((monotonic() - started_clock) * 1000), 0),
                    provider_request_id=exc.provider_request_id,
                    provider_response_id=exc.provider_response_id,
                    usage=ProviderUsage(pricing_version=call.provider_policy.pricing_version),
                    error_type=exc.error_type,
                    error_message=str(exc)[:1000],
                    http_status=exc.http_status,
                    request_sent=_request_sent(exc),
                )
                if self._attempt_guard is not None:
                    self._attempt_guard.after_provider_attempt(
                        attempt_call,
                        failed_attempt,
                    )
                self._journal_finished(attempt_call, failed_attempt)
                attempts.append(failed_attempt)
                if not exc.retryable or attempts_used >= maximum_attempts:
                    raise ReviewerProviderExhaustedError(
                        f"reviewer provider {call.provider!r} failed "
                        f"after {attempts_used} "
                        f"attempt{'s' if attempts_used != 1 else ''}",
                        tuple(attempts),
                    ) from exc
            except Exception as exc:
                completed_at = datetime.now(UTC)
                failed_attempt = ProviderAttempt(
                    attempt_number=attempt,
                    status="invalid_output",
                    started_at=started_at,
                    completed_at=completed_at,
                    latency_ms=max(int((monotonic() - started_clock) * 1000), 0),
                    provider_request_id=(
                        result.provider_request_id if result is not None else None
                    ),
                    provider_response_id=(
                        result.provider_response_id if result is not None else None
                    ),
                    finish_status=(result.finish_status if result is not None else None),
                    usage=(
                        result.usage
                        if result is not None
                        else ProviderUsage(pricing_version=call.provider_policy.pricing_version)
                    ),
                    error_type="invalid_output",
                    error_message="provider output failed the reviewer contract",
                    request_sent=True if result is not None else None,
                )
                if self._attempt_guard is not None:
                    self._attempt_guard.after_provider_attempt(
                        attempt_call,
                        failed_attempt,
                    )
                self._journal_finished(attempt_call, failed_attempt)
                attempts.append(failed_attempt)
                if result is not None:
                    raise ReviewerOutputRejectedError(
                        f"reviewer provider {call.provider!r} returned invalid output",
                        tuple(attempts),
                        output=result.output,
                        reason=str(exc)[:1000],
                    ) from exc
                raise ReviewerProviderExhaustedError(
                    f"reviewer provider {call.provider!r} returned invalid output",
                    tuple(attempts),
                ) from exc
            attempt += 1


def _request_sent(exc: ReviewerProviderError) -> bool | None:
    """What an adapter error says about the network. Adapters set it on every branch; an answer
    from the provider (an HTTP status, a request or response id) proves the request was sent
    even where an adapter left it unset. None only when genuinely unknown."""
    if exc.request_sent is not None:
        return exc.request_sent
    if exc.http_status is not None or exc.provider_request_id or exc.provider_response_id:
        return True
    return None


class FakeReviewerRuntime:
    """Deterministic runtime for orchestration and ledger tests."""

    def __init__(
        self,
        responses: Mapping[tuple[ReviewerSlot, ReviewStage, int], ReviewOutput],
    ) -> None:
        self._responses = dict(responses)
        self.calls: list[ReviewCall] = []

    def review(self, call: ReviewCall) -> ReviewerExecution:
        key = (call.slot, call.stage, call.round)
        try:
            response = self._responses[key]
        except KeyError as exc:
            raise LookupError(f"no fake reviewer response registered for {key}") from exc
        self.calls.append(call)
        return ReviewerExecution(output=response)
