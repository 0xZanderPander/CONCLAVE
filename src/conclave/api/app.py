from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, text

from conclave.api.auth import (
    CallerAuthenticator,
    CallerPrincipal,
    LocalFixtureAuthenticator,
    StaticBearerAuthenticator,
    scope_dependency,
)
from conclave.auditing.verification import AuditVerificationError, AuditVerifier
from conclave.config import Settings
from conclave.contracts.validation import ContractValidationError
from conclave.database import create_database_engine, create_session_factory
from conclave.domain.enums import ReviewState
from conclave.evaluation.service import ReviewerEvaluationService
from conclave.feedback import FeedbackIntakeService
from conclave.fixtures import load_all_plan_revisions
from conclave.intake import ReviewIntakeService
from conclave.ledger.repository import (
    LedgerConflictError,
    LedgerRepository,
    ReviewRecoveryError,
    WorkItemClaimError,
    create_schema,
)
from conclave.orchestration.service import FixturePath, ReviewOrchestrator
from conclave.reviewers.factory import build_reviewer_runtime
from conclave.reviewers.runtime import ReviewerRuntime
from conclave.scheduling.service import SchedulerService
from conclave.scheduling.worker import FixtureWorker


class RunFixtureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: FixturePath


class SchedulerTickRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: datetime


class RetryWorkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    additional_attempts: int = 1


class CancelWorkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


class RecoverCrossReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


#: The states a run ends in when a reviewer's call or output fails.
REVIEWER_FAILURE_STATES = frozenset(
    {
        ReviewState.REVIEWER_A_FAILED.value,
        ReviewState.REVIEWER_B_FAILED.value,
        ReviewState.CROSS_REVIEW_FAILED.value,
        ReviewState.REVIEWER_C_FAILED.value,
    }
)


def create_app(
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    initialize_schema: bool = False,
    seed_design_fixtures: bool = False,
    authenticator: CallerAuthenticator | None = None,
    reviewer_runtime: ReviewerRuntime | None = None,
) -> FastAPI:
    settings = settings or Settings.from_environment()
    engine = engine or create_database_engine(settings)
    if initialize_schema:
        create_schema(engine)

    repository = LedgerRepository(create_session_factory(engine))
    if seed_design_fixtures:
        for revision in load_all_plan_revisions():
            repository.add_plan_revision(revision)

    intake = ReviewIntakeService(repository)
    feedback_intake = FeedbackIntakeService(repository)
    evaluation = ReviewerEvaluationService(repository)
    scheduler = SchedulerService(
        repository,
        max_attempts=settings.worker_max_attempts,
    )
    orchestrator = ReviewOrchestrator(
        repository,
        reviewer_runtime or build_reviewer_runtime(settings),
    )
    worker = FixtureWorker(repository, intake, orchestrator)
    auditor = AuditVerifier(repository)
    if authenticator is None:
        authenticator = (
            StaticBearerAuthenticator.from_json(settings.caller_credentials_json)
            if settings.caller_auth_mode == "static_bearer"
            and settings.caller_credentials_json is not None
            else LocalFixtureAuthenticator()
        )
    submit_dependency = scope_dependency(authenticator, "reviews:submit")
    read_dependency = scope_dependency(authenticator, "reviews:read")
    events_dependency = scope_dependency(authenticator, "events:read")
    feedback_dependency = scope_dependency(authenticator, "feedback:submit")
    feedback_read_dependency = scope_dependency(authenticator, "feedback:read")
    evaluation_read_dependency = scope_dependency(authenticator, "evaluations:read")
    operations_dependency = scope_dependency(authenticator, "operations:manage")

    app = FastAPI(
        title="Conclave",
        version="0.1.0",
        description="Local fixture API for the independent Conclave review kernel.",
    )
    app.state.engine = engine
    app.state.repository = repository
    app.state.intake = intake
    app.state.feedback_intake = feedback_intake
    app.state.evaluation = evaluation
    app.state.scheduler = scheduler
    app.state.orchestrator = orchestrator
    app.state.worker = worker
    app.state.auditor = auditor
    app.state.authenticator = authenticator

    def stopped_review(session_id: str, exc: Exception) -> HTTPException | None:
        """A run that ended because a reviewer's output broke the pack's contract (or any other
        failure the orchestrator records as a reviewer failure) is a stopped review, reported as
        409 with its state -- not a server error. None when the review did not stop that way: the
        caller re-raises the original error."""
        record = repository.get_session(session_id)
        state = record.current_state if record is not None else None
        if state not in REVIEWER_FAILURE_STATES:
            return None
        return HTTPException(
            status_code=409,
            detail=f"the review stopped in {state}: {str(exc)[:500]}",
        )

    def authorize_session(principal: CallerPrincipal, session_id: str) -> None:
        if principal.caller_id is None:
            return
        record = repository.get_session(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail="review session not found")
        if record.caller_id != principal.caller_id:
            raise HTTPException(status_code=403, detail="review session belongs to another caller")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict[str, str]:
        try:
            with engine.connect() as connection:
                connection.execute(text("select 1"))
        except Exception as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ready"}

    @app.post("/reviews", status_code=201)
    def create_review(
        document: dict[str, Any],
        principal: Annotated[CallerPrincipal, Depends(submit_dependency)],
    ) -> dict[str, Any]:
        if (
            principal.caller_id is not None
            and document.get("caller", {}).get("caller_id") != principal.caller_id
        ):
            raise HTTPException(
                status_code=403,
                detail="request caller does not match the authenticated principal",
            )
        try:
            result = intake.accept(document)
        except ContractValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LedgerConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "review_session_id": result.session_id,
            "snapshot_hash": result.snapshot_hash,
            "task_pack_hash": result.task_pack_hash,
            "state": result.state.value,
            "optimization_eligible": result.optimization_eligible,
            "material": result.material,
            "eligibility_reasons": list(result.eligibility_reasons),
        }

    @app.get("/reviews/{session_id}")
    def get_review(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(read_dependency)],
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        record = repository.get_session(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail="review session not found")
        snapshot = repository.get_snapshot(session_id)
        return {
            "review_session_id": record.session_id,
            "occurrence_id": record.occurrence_id,
            "plan_id": record.plan_id,
            "plan_revision": record.plan_revision,
            "evidence_version": record.evidence_version,
            "state": record.current_state,
            "snapshot_hash": snapshot.content_hash if snapshot else None,
        }

    @app.post("/reviews/{session_id}/run")
    def run_review(
        session_id: str,
        request: RunFixtureRequest,
        principal: Annotated[CallerPrincipal, Depends(submit_dependency)],
    ) -> dict[str, str]:
        authorize_session(principal, session_id)
        try:
            state = orchestrator.run_fixture_path(session_id, request.path)
        except Exception as exc:
            # A stopped review is classified first, whatever the error's type.
            stopped = stopped_review(session_id, exc)
            if stopped is not None:
                raise stopped from exc
            if isinstance(exc, LookupError):
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if isinstance(exc, RuntimeError):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise
        return {"review_session_id": session_id, "state": state.value}

    @app.post("/reviews/{session_id}/run-auto")
    def run_review_automatically(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(submit_dependency)],
    ) -> dict[str, str]:
        authorize_session(principal, session_id)
        try:
            state = orchestrator.run(session_id)
        except Exception as exc:
            # A stopped review is classified first, whatever the error's type.
            stopped = stopped_review(session_id, exc)
            if stopped is not None:
                raise stopped from exc
            if isinstance(exc, LookupError):
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if isinstance(exc, RuntimeError):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise
        return {"review_session_id": session_id, "state": state.value}

    @app.get("/reviews/{session_id}/provider-calls")
    def get_provider_calls(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(read_dependency)],
    ) -> dict[str, Any]:
        """Every provider attempt this review made, journaled before it could leave: its
        outcome (response id, the HTTP status of an error answer, whether it was sent) or none
        yet. For a caller that accounts for the model calls its reviews make."""
        authorize_session(principal, session_id)
        # The state is read BEFORE the calls. A call is journaled only while the session can
        # make calls, under the same row lock as every state change: so when ``calls_closed`` is
        # true, the list holds every call this review will ever make (outcomes may still land).
        # A failed cross review with no lifetime attempts left is closed too.
        record = repository.get_session(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail="review session not found")
        closed = repository.provider_calls_closed(session_id)
        calls = repository.list_provider_calls(session_id)
        return {
            "review_session_id": session_id,
            "state": record.current_state,
            "calls_closed": closed,
            "calls": [
                {
                    "slot": call.slot,
                    "stage": call.stage,
                    "round": call.round,
                    "attempt_number": call.attempt_number,
                    "provider": call.provider,
                    "model": call.model,
                    "started_at": call.started_at.isoformat(),
                    "completed_at": (
                        call.completed_at.isoformat() if call.completed_at else None
                    ),
                    "status": call.status,
                    "provider_response_id": call.provider_response_id,
                    "http_status": call.http_status,
                    "request_sent": call.request_sent,
                    "error_type": call.error_type,
                }
                for call in calls
            ],
        }

    @app.get("/reviews/{session_id}/result")
    def get_review_result(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(read_dependency)],
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        result = repository.get_result(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="review result not found")
        return result.document

    @app.post("/reviews/{session_id}/feedback", status_code=201)
    def submit_review_feedback(
        session_id: str,
        document: dict[str, Any],
        principal: Annotated[CallerPrincipal, Depends(feedback_dependency)],
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        session = repository.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="review session not found")
        try:
            accepted = feedback_intake.accept(
                session_id=session_id,
                caller_id=principal.caller_id or session.caller_id,
                document=document,
            )
            evaluated = evaluation.evaluate(session_id)
        except ContractValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LedgerConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "feedback_id": accepted.feedback_id,
            "feedback_hash": accepted.feedback_hash,
            "review_session_id": accepted.session_id,
            "state": evaluated.state.value,
            "evaluation_candidate_id": evaluated.candidate_id,
            "evaluation_candidate_hash": evaluated.candidate_hash,
        }

    @app.get("/reviews/{session_id}/feedback")
    def get_review_feedback(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(feedback_read_dependency)],
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        feedback = repository.get_feedback(session_id)
        if feedback is None:
            raise HTTPException(status_code=404, detail="review feedback not found")
        return feedback.document

    @app.get("/reviews/{session_id}/evaluation")
    def get_review_evaluation(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(evaluation_read_dependency)],
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        candidate = repository.get_evaluation_candidate(session_id)
        if candidate is None:
            raise HTTPException(
                status_code=404,
                detail="review evaluation candidate not found",
            )
        return candidate.document

    @app.get("/evaluations/metrics")
    def get_evaluation_metrics(
        _principal: Annotated[
            CallerPrincipal,
            Depends(operations_dependency),
        ],
    ) -> dict[str, Any]:
        metrics = evaluation.metrics()
        return {
            "interpretation": metrics.interpretation,
            "candidate_count": metrics.candidate_count,
            "panel_change_rate": metrics.panel_change_rate,
            "caller_preferred_panel_rate": (
                metrics.caller_preferred_panel_rate
            ),
            "average_additional_issue_count": (
                metrics.average_additional_issue_count
            ),
            "cross_review_resolution_rate": (
                metrics.cross_review_resolution_rate
            ),
            "reviewer_c_invocation_rate": metrics.reviewer_c_invocation_rate,
            "caller_override_rate": metrics.caller_override_rate,
            "routes": {
                route: {
                    "candidate_count": values.candidate_count,
                    "average_latency_ms": values.average_latency_ms,
                    "total_cost_usd": values.total_cost_usd,
                    "average_cost_usd": values.average_cost_usd,
                }
                for route, values in metrics.routes.items()
            },
        }

    @app.get("/reviews/{session_id}/audit")
    def verify_review_audit(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(read_dependency)],
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        try:
            verification = auditor.verify_session(session_id)
        except AuditVerificationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "review_session_id": verification.session_id,
            "path": verification.path,
            "final_state": verification.final_state.value,
            "event_count": verification.event_count,
            "invocation_count": verification.invocation_count,
            "result_hash": verification.result_hash,
            "feedback_hash": verification.feedback_hash,
            "evaluation_hash": verification.evaluation_hash,
        }

    @app.get("/review-sessions/{session_id}/events")
    def get_review_events(
        session_id: str,
        principal: Annotated[CallerPrincipal, Depends(events_dependency)],
        after_sequence: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        authorize_session(principal, session_id)
        if repository.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="review session not found")
        events = repository.list_events(
            session_id,
            after_sequence=after_sequence,
            limit=limit,
        )
        return {
            "stream_id": session_id,
            "after_sequence": after_sequence,
            "next_sequence": (events[-1].sequence if events else after_sequence),
            "events": [event.model_dump(mode="json", by_alias=True) for event in events],
        }

    @app.post("/scheduler/tick")
    def scheduler_tick(
        request: SchedulerTickRequest,
        _principal: Annotated[CallerPrincipal, Depends(operations_dependency)],
    ) -> dict[str, Any]:
        work = scheduler.tick(request.at)
        return {
            "scheduled": [
                {
                    "plan_id": item.plan_id,
                    "plan_revision": item.plan_revision,
                    "occurrence_id": item.occurrence_id,
                    "work_item_id": item.work_item_id,
                    "due_at": item.due_at,
                    "slots_due": sorted(slot.value for slot in item.slots_due),
                }
                for item in work
            ]
        }

    @app.post("/worker/run-once")
    def worker_run_once(
        _principal: Annotated[CallerPrincipal, Depends(operations_dependency)],
        worker_id: str = "local-worker",
        path: FixturePath | None = None,
    ) -> dict[str, Any]:
        result = worker.run_once(
            worker_id=worker_id,
            now=datetime.now(UTC),
            path=path,
            lease_seconds=settings.worker_lease_seconds,
            retry_delay_seconds=settings.worker_retry_delay_seconds,
        )
        if result is None:
            return {"processed": False}
        return {
            "processed": True,
            "work_item_id": result.work_item_id,
            "occurrence_id": result.occurrence_id,
            "review_session_id": result.session_id,
            "state": result.state.value,
        }

    @app.get("/operations/status")
    def operations_status(
        _principal: Annotated[CallerPrincipal, Depends(operations_dependency)],
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        metrics = repository.queue_metrics(now)
        provider_metrics = repository.provider_metrics()
        stale_processes = repository.stale_processes(
            now=now,
            stale_after_seconds=settings.process_stale_after_seconds,
        )
        return {
            "at": now,
            "queue": {
                "counts": metrics.counts,
                "oldest_claimable_at": metrics.oldest_claimable_at,
                "expired_leases": metrics.expired_leases,
            },
            "provider_attempts": {
                "counts": provider_metrics.counts,
                "total_tokens": provider_metrics.total_tokens,
                "total_cost_usd": provider_metrics.total_cost_usd,
                "average_latency_ms": provider_metrics.average_latency_ms,
                "last_completed_at": provider_metrics.last_completed_at,
            },
            "processes": [
                {
                    "process_id": process.process_id,
                    "process_type": process.process_type,
                    "status": process.status,
                    "heartbeat_at": process.heartbeat_at,
                    "metadata": process.process_metadata,
                }
                for process in repository.list_processes()
            ],
            "stale_process_ids": [process.process_id for process in stale_processes],
        }

    @app.post("/operations/work-items/{work_item_id}/retry")
    def retry_work_item(
        work_item_id: str,
        request: RetryWorkRequest,
        _principal: Annotated[CallerPrincipal, Depends(operations_dependency)],
    ) -> dict[str, Any]:
        try:
            item = repository.retry_dead_letter(
                work_item_id=work_item_id,
                now=datetime.now(UTC),
                additional_attempts=request.additional_attempts,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, WorkItemClaimError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"work_item_id": item.work_item_id, "status": item.status}

    @app.post("/operations/work-items/{work_item_id}/cancel")
    def cancel_work_item(
        work_item_id: str,
        request: CancelWorkRequest,
        _principal: Annotated[CallerPrincipal, Depends(operations_dependency)],
    ) -> dict[str, Any]:
        try:
            item = repository.cancel_work_item(
                work_item_id=work_item_id,
                now=datetime.now(UTC),
                reason=request.reason,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except WorkItemClaimError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"work_item_id": item.work_item_id, "status": item.status}

    @app.post("/operations/reviews/{session_id}/recover-cross-review")
    def recover_cross_review(
        session_id: str,
        request: RecoverCrossReviewRequest,
        principal: Annotated[
            CallerPrincipal,
            Depends(operations_dependency),
        ],
    ) -> dict[str, Any]:
        try:
            session = repository.recover_cross_review(
                session_id=session_id,
                operator_id=principal.caller_id or "local-operator",
                reason=request.reason,
                recovered_at=datetime.now(UTC),
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, ReviewRecoveryError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "review_session_id": session.session_id,
            "state": session.current_state,
        }

    return app


app = create_app()
