"""Ledger-backed provider call journal.

Every provider attempt a review makes is written to the ledger before the request can leave,
then completed with its outcome: the provider's response id, the HTTP status of an error answer,
and whether the request was ever sent. A caller who pays for its reviews' model calls can
account for each one -- including a call whose process died mid-request, which stays visible as
started with no outcome -- by reading ``GET /reviews/{session_id}/provider-calls``. Conclave
makes no call out and holds no caller credential for this: the caller reads.

The journal also fences spending: each attempt's number is allocated durably (a crashed or
concurrent runner never reuses one, and the reviewer call's attempt limit holds across
restarts), and no attempt starts once the session is in a state that makes no more provider
calls -- checked under the same row lock every state change takes, so a caller that sees such a
state has every call the review will ever make.
"""

from datetime import UTC, datetime

from conclave.ledger.repository import LedgerRepository
from conclave.reviewers.runtime import ProviderAttempt, ReviewCall


class LedgerProviderCallJournal:
    def __init__(self, repository: LedgerRepository) -> None:
        self._repository = repository

    def started(self, call: ReviewCall, *, max_attempt_number: int) -> int:
        return self._repository.start_provider_call(
            session_id=call.session_id,
            slot=call.slot.value,
            stage=call.stage.value,
            round_number=call.round,
            attempt_number=call.attempt_number,
            max_attempt_number=max_attempt_number,
            provider=call.provider,
            model=call.model,
            started_at=datetime.now(UTC),
        )

    def finished(self, call: ReviewCall, attempt: ProviderAttempt) -> None:
        self._repository.finish_provider_call(
            session_id=call.session_id,
            slot=call.slot.value,
            stage=call.stage.value,
            round_number=call.round,
            attempt=attempt,
        )
