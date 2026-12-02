"""Journal every provider attempt before it can leave, completed with its outcome.

Revision ID: 20261202_0012
Revises: 20260728_0011

The downgrade refuses while the journal holds any row: each is the only durable record of a
provider call that may have been billed (a started row with no outcome included). On PostgreSQL
the table is locked ACCESS EXCLUSIVE before the check, so no row can be written around it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261202_0012"
down_revision: str | None = "20260728_0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "provider_calls",
        sa.Column("call_id", sa.String(length=160), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(length=160),
            sa.ForeignKey("review_sessions.session_id"),
            nullable=False,
        ),
        sa.Column("slot", sa.String(length=10), nullable=False),
        sa.Column("stage", sa.String(length=60), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=80), nullable=False),
        sa.Column("model", sa.String(length=200), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(length=40)),
        sa.Column("provider_response_id", sa.String(length=200)),
        sa.Column("http_status", sa.Integer()),
        sa.Column("request_sent", sa.Boolean()),
        sa.Column("error_type", sa.String(length=100)),
        sa.UniqueConstraint(
            "session_id", "slot", "stage", "round", "attempt_number", name="uq_provider_call"
        ),
    )
    op.create_index("ix_provider_calls_session_id", "provider_calls", ["session_id"])

    if op.get_bind().dialect.name == "postgresql":
        op.execute(sa.text('ALTER TABLE public."provider_calls" ENABLE ROW LEVEL SECURITY'))
        op.execute(
            sa.text(
                'REVOKE ALL PRIVILEGES ON TABLE public."provider_calls" '
                "FROM anon, authenticated, service_role"
            )
        )


DOWNGRADE_GUARD = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM provider_calls LIMIT 1) THEN
    RAISE EXCEPTION 'CONCLAVE-DOWNGRADE-REFUSED revision=20261202_0012 nonempty=provider_calls'
      USING ERRCODE = 'restrict_violation',
            HINT = 'The provider call journal is the only record of calls that may have been '
                   'billed.';
  END IF;
END $$
"""


class PopulatedJournalError(RuntimeError):
    pass


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text("LOCK TABLE provider_calls IN ACCESS EXCLUSIVE MODE"))
        op.execute(sa.text(DOWNGRADE_GUARD))
    elif bind.execute(sa.text("SELECT 1 FROM provider_calls LIMIT 1")).first() is not None:
        raise PopulatedJournalError(
            "CONCLAVE-DOWNGRADE-REFUSED revision=20261202_0012 nonempty=provider_calls"
        )
    op.drop_index("ix_provider_calls_session_id", table_name="provider_calls")
    op.drop_table("provider_calls")
