"""Ledger-backed provider call journal.

Every provider attempt a review makes is written to the ledger before the request can leave,
then completed with its outcome: the provider's response id, the HTTP status of an error answer,
and whether the request was ever sent. A caller who pays for its reviews' model calls can
account for each one -- including a call whose process died mid-request, which stays visible as
started with no outcome -- by reading ``GET /reviews/{session_id}/provider-calls``. Conclave
makes no call out and holds no caller credential for this: the caller reads.
"""

from datetime import UTC, datetime

from conclave.ledger.repository import LedgerRepository
from conclave.reviewers.runtime import ProviderAttempt, ReviewCall


class LedgerProviderCallJournal:
    def __init__(self, repository: LedgerRepository) -> None:
        self._repository = repository

    def started(self, call: ReviewCall) -> None:
        self._repository.start_provider_call(
            session_id=call.session_id,
            slot=call.slot.value,
            stage=call.stage.value,
            round_number=call.round,
            attempt_number=call.attempt_number,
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
