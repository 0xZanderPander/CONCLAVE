"""Provider call journal on PostgreSQL: the spend fence under real locks, and the migration's
refusal to drop a populated journal.

``CONCLAVE_TEST_DATABASE_URL``: the shared integration database (rows are cleaned up).
``CONCLAVE_MIGRATION_TEST_DATABASE_URL``: a DISPOSABLE database the migration tests upgrade and
downgrade; never point it at one that matters.
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from conclave.fixtures import load_design_plan_revisions, load_request_fixture
from conclave.intake import ReviewIntakeService
from conclave.ledger.repository import LedgerRepository
from conclave.reviewers.runtime import ProviderCallsClosedError

POSTGRES_TEST_URL = os.getenv("CONCLAVE_TEST_DATABASE_URL")
MIGRATION_TEST_URL = os.getenv("CONCLAVE_MIGRATION_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[1]
CALL = {"slot": "A", "stage": "independent", "round_number": 1}


def _session(repository: LedgerRepository, token: str) -> tuple[str, str]:
    """A fresh plan and review session; returns (plan_id, session_id)."""
    plan_id = f"integration-journal-{token}"
    revision = load_design_plan_revisions()[0].model_copy(
        update={"plan_id": plan_id, "deployment_id": f"integration-journal-deployment-{token}"}
    )
    repository.add_plan_revision(revision)
    document = load_request_fixture()
    document["caller"]["caller_id"] = f"integration-journal-caller-{token}"
    document["idempotency_key"] = f"integration-journal:{token}"
    document["evidence_version"] = f"integration-journal-evidence-{token}"
    document["review_plan_ref"] = plan_id
    document["review_plan_revision"] = revision.revision
    document["review_trigger"] = {
        "occurrence_id": f"integration-journal-occurrence-{token}",
        "kind": "manual",
        "due_at": "2026-07-24T08:00:00Z",
    }
    return plan_id, ReviewIntakeService(repository).accept(document).session_id


def _start(repository: LedgerRepository, session_id: str, number: int = 1, limit: int = 5):
    return repository.start_provider_call(
        session_id=session_id,
        **CALL,
        attempt_number=number,
        max_attempt_number=limit,
        provider="openai",
        model="m",
        started_at=datetime.now(UTC),
    )


def _clean(engine, plan_id: str, session_id: str) -> None:
    streams = (
        "entity_id = :s or entity_id like :p",
        {"s": session_id, "p": f"{plan_id}%"},
    )
    occurrence = f"integration-journal-occurrence-{plan_id.rsplit('-', 1)[-1]}"
    with engine.begin() as connection:
        where, values = streams
        values = {**values, "o": occurrence}
        connection.execute(
            text(
                "delete from event_deliveries where event_id in (select event_id from "
                f"audit_events where {where} or entity_id = :o)"
            ),
            values,
        )
        connection.execute(
            text(f"delete from audit_events where {where} or entity_id = :o"), values
        )
        connection.execute(
            text(
                "delete from event_streams where stream_id = :s or stream_id like :p "
                "or stream_id = :o"
            ),
            values,
        )
        if connection.scalar(text("select to_regclass('public.rejected_outputs')")) is not None:
            connection.execute(
                text("delete from rejected_outputs where session_id = :s"), {"s": session_id}
            )
        for table_name in ("provider_calls", "reviewer_invocations", "request_snapshots"):
            connection.execute(
                text(f"delete from {table_name} where session_id = :s"), {"s": session_id}
            )
        connection.execute(
            text("delete from review_sessions where session_id = :s"), {"s": session_id}
        )
        for table_name in (
            "review_occurrences",
            "reviewer_slots",
            "review_plan_revisions",
            "review_plans",
        ):
            connection.execute(text(f"delete from {table_name} where plan_id = :p"), {"p": plan_id})


def _until_waiting_on_a_lock(engine, database: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as connection:
            waiting = connection.scalar(
                text(
                    "select count(*) from pg_stat_activity where datname = :d "
                    "and wait_event_type = 'Lock'"
                ),
                {"d": database},
            )
        if waiting:
            return
        time.sleep(0.05)
    raise AssertionError("nothing ever waited on the lock")


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="CONCLAVE_TEST_DATABASE_URL is required")
def test_postgres_a_call_racing_the_closing_state_change_waits_and_is_refused() -> None:
    """Runner B closes the review (row lock held, not yet committed) while runner A is about to
    retry: A's journal start waits for the lock, then sees the closed state and starts
    nothing."""
    assert POSTGRES_TEST_URL is not None
    engine = create_engine(POSTGRES_TEST_URL, pool_pre_ping=True)
    repository = LedgerRepository(sessionmaker(engine, expire_on_commit=False, class_=Session))
    plan_id, session_id = _session(repository, uuid4().hex[:12])
    try:
        assert _start(repository, session_id) == 1
        closer = engine.connect()
        transaction = closer.begin()
        closer.execute(
            text("update review_sessions set current_state = 'cancelled' where session_id = :s"),
            {"s": session_id},
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            retry = executor.submit(_start, repository, session_id, 2)
            try:
                _until_waiting_on_a_lock(engine, engine.url.database)
            finally:  # release the lock whatever happened, or cleanup would wait forever
                transaction.commit()
                closer.close()
            with pytest.raises(ProviderCallsClosedError):
                retry.result(timeout=20)
        assert [row.attempt_number for row in repository.list_provider_calls(session_id)] == [1]
    finally:
        _clean(engine, plan_id, session_id)
        engine.dispose()


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="CONCLAVE_TEST_DATABASE_URL is required")
def test_postgres_concurrent_runners_never_share_an_attempt() -> None:
    assert POSTGRES_TEST_URL is not None
    engine = create_engine(POSTGRES_TEST_URL, pool_pre_ping=True)
    repository = LedgerRepository(sessionmaker(engine, expire_on_commit=False, class_=Session))
    plan_id, session_id = _session(repository, uuid4().hex[:12])
    start = Barrier(3)
    try:

        def runner(_position: int) -> int:
            start.wait()
            return _start(repository, session_id, 1)

        with ThreadPoolExecutor(max_workers=3) as executor:
            numbers = sorted(executor.map(runner, range(3)))
        assert numbers == [1, 2, 3]
        assert len(repository.list_provider_calls(session_id)) == 3
    finally:
        _clean(engine, plan_id, session_id)
        engine.dispose()


# ------------------------------------------------------------------ the migration


def _alembic(*arguments: str) -> subprocess.CompletedProcess:
    assert MIGRATION_TEST_URL is not None
    return subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=ROOT,
        env={**os.environ, "CONCLAVE_DATABASE_URL": MIGRATION_TEST_URL},
        capture_output=True,
        text=True,
        timeout=120,
    )


def _journal_exists(engine) -> bool:
    with engine.connect() as connection:
        return connection.scalar(text("select to_regclass('public.provider_calls')")) is not None


@pytest.mark.skipif(
    not MIGRATION_TEST_URL, reason="CONCLAVE_MIGRATION_TEST_DATABASE_URL (disposable) is required"
)
def test_postgres_a_populated_journal_is_never_dropped() -> None:
    assert MIGRATION_TEST_URL is not None
    assert _alembic("upgrade", "head").returncode == 0
    engine = create_engine(MIGRATION_TEST_URL, pool_pre_ping=True)
    repository = LedgerRepository(sessionmaker(engine, expire_on_commit=False, class_=Session))
    plan_id, session_id = _session(repository, uuid4().hex[:12])
    try:
        _start(repository, session_id)  # started, no outcome: possibly billed
        refused = _alembic("downgrade", "20260728_0011")
        assert refused.returncode != 0
        assert "CONCLAVE-DOWNGRADE-REFUSED" in refused.stderr
        assert _journal_exists(engine) and len(repository.list_provider_calls(session_id)) == 1

        # a writer racing the downgrade: the lock comes before the check
        with engine.begin() as connection:
            connection.execute(text("delete from provider_calls"))
        writer = engine.connect()
        transaction = writer.begin()
        writer.execute(
            text(
                "insert into provider_calls (call_id, session_id, slot, stage, round, "
                "attempt_number, provider, model, started_at) values ('pcall_race', :s, 'A', "
                "'independent', 1, 7, 'openai', 'm', now())"
            ),
            {"s": session_id},
        )
        downgrade = subprocess.Popen(
            [sys.executable, "-m", "alembic", "downgrade", "20260728_0011"],
            cwd=ROOT,
            env={**os.environ, "CONCLAVE_DATABASE_URL": MIGRATION_TEST_URL},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            try:
                _until_waiting_on_a_lock(engine, engine.url.database)
            finally:
                transaction.commit()
                writer.close()
            _out, err = downgrade.communicate(timeout=120)
        finally:
            if downgrade.poll() is None:
                downgrade.kill()
        assert downgrade.returncode != 0 and "CONCLAVE-DOWNGRADE-REFUSED" in err
        assert _journal_exists(engine)

        # empty: the downgrade runs, and the upgrade restores the journal
        with engine.begin() as connection:
            connection.execute(text("delete from provider_calls"))
        assert _alembic("downgrade", "20260728_0011").returncode == 0
        assert not _journal_exists(engine)
        assert _alembic("upgrade", "head").returncode == 0
        assert _journal_exists(engine)
    finally:
        if _journal_exists(engine):
            _clean(engine, plan_id, session_id)
        engine.dispose()


def _fail_cross_review(engine, session_id: str) -> None:
    """Put the review where a cross-review call failed with attempts left: recoverable."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "insert into reviewer_invocations (invocation_id, session_id, reviewer_slot, "
                "reviewer_type, stage, round, snapshot_hash, prompt_version, schema_version, "
                "status, attempt_count, created_at) values (:i, :s, 'A', 'primary', "
                "'cross_review', 2, :h, 'p', 's', 'failed', 1, now())"
            ),
            {"i": f"inv_{session_id}", "s": session_id, "h": "sha256:" + "0" * 64},
        )
        connection.execute(
            text(
                "update review_sessions set current_state = 'cross_review_failed' "
                "where session_id = :s"
            ),
            {"s": session_id},
        )


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="CONCLAVE_TEST_DATABASE_URL is required")
def test_postgres_a_closure_read_and_a_recovery_never_interleave(monkeypatch) -> None:
    """The closure reader has loaded the failed state; a recovery must wait for it to finish
    rather than commit between its reads (which made it see no failed invocation and report a
    recovering review closed)."""
    assert POSTGRES_TEST_URL is not None
    engine = create_engine(POSTGRES_TEST_URL, pool_pre_ping=True)
    repository = LedgerRepository(sessionmaker(engine, expire_on_commit=False, class_=Session))
    plan_id, session_id = _session(repository, uuid4().hex[:12])
    loaded, proceed = Event(), Event()
    original = LedgerRepository._calls_closed

    def paused(self, db, session):
        loaded.set()
        assert proceed.wait(timeout=30)
        return original(self, db, session)

    monkeypatch.setattr(LedgerRepository, "_calls_closed", paused)
    try:
        _fail_cross_review(engine, session_id)
        with ThreadPoolExecutor(max_workers=2) as executor:
            reader = executor.submit(repository.provider_calls_closed, session_id)
            try:
                assert loaded.wait(timeout=20)
                recovery = executor.submit(
                    repository.recover_cross_review,
                    session_id=session_id,
                    operator_id="operator_test",
                    reason="Provider access restored.",
                    recovered_at=datetime.now(UTC),
                )
                _until_waiting_on_a_lock(engine, engine.url.database)
            finally:  # release the reader whatever happened, or cleanup would wait forever
                proceed.set()
            assert reader.result(timeout=20) is False      # recoverable: open
            recovery.result(timeout=20)
        monkeypatch.setattr(LedgerRepository, "_calls_closed", original)
        assert repository.get_session(session_id).current_state == "cross_review"
        assert repository.provider_calls_closed(session_id) is False
    finally:
        proceed.set()
        _clean(engine, plan_id, session_id)
        engine.dispose()


def _table_exists(engine, name: str) -> bool:
    with engine.connect() as connection:
        return connection.scalar(text(f"select to_regclass('public.{name}')")) is not None


@pytest.mark.skipif(
    not MIGRATION_TEST_URL, reason="CONCLAVE_MIGRATION_TEST_DATABASE_URL (disposable) is required"
)
def test_postgres_kept_rejected_outputs_are_never_dropped() -> None:
    assert MIGRATION_TEST_URL is not None
    assert _alembic("upgrade", "head").returncode == 0
    engine = create_engine(MIGRATION_TEST_URL, pool_pre_ping=True)
    repository = LedgerRepository(sessionmaker(engine, expire_on_commit=False, class_=Session))
    plan_id, session_id = _session(repository, uuid4().hex[:12])
    try:
        _fail_cross_review(engine, session_id)
        repository.record_rejected_output(
            invocation_id=f"inv_{session_id}",
            attempt_number=1,
            reason="finding is an inference and must say how else it could be",
            output={"summary": "kept for diagnosis"},
            retried=True,
            recorded_at=datetime.now(UTC),
        )
        refused = _alembic("downgrade", "20261202_0012")
        assert refused.returncode != 0
        assert "CONCLAVE-DOWNGRADE-REFUSED revision=20261206_0013" in refused.stderr
        [kept] = repository.list_rejected_outputs(session_id)
        assert kept.output == {"summary": "kept for diagnosis"} and kept.retried

        with engine.begin() as connection:
            connection.execute(text("delete from rejected_outputs"))
        assert _alembic("downgrade", "20261202_0012").returncode == 0
        assert not _table_exists(engine, "rejected_outputs")
        assert _alembic("upgrade", "head").returncode == 0
        assert _table_exists(engine, "rejected_outputs")
    finally:
        _clean(engine, plan_id, session_id)
        engine.dispose()
