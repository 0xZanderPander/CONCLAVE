"""Keep every reviewer output Conclave refused, with why.

Revision ID: 20261206_0013
Revises: 20261202_0012

A provider can answer with output that fails the reviewer contract: it does not parse into the
pack's shape, or it breaks one of the pack's rules. That output used to be dropped, leaving only
the error, so a failed review could not be diagnosed. Each refused output is now kept with the
reason, the attempt it came from and whether Conclave asked again.

The downgrade refuses while the table holds any row (it is the only copy of those outputs). On
PostgreSQL the table is locked ACCESS EXCLUSIVE before the check.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_0013"
down_revision: str | None = "20261202_0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rejected_outputs",
        sa.Column("rejection_id", sa.String(length=160), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(length=160),
            sa.ForeignKey("review_sessions.session_id"),
            nullable=False,
        ),
        sa.Column(
            "invocation_id",
            sa.String(length=160),
            sa.ForeignKey("reviewer_invocations.invocation_id"),
            nullable=False,
        ),
        sa.Column("slot", sa.String(length=10), nullable=False),
        sa.Column("stage", sa.String(length=60), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("output", sa.JSON()),
        sa.Column("retried", sa.Boolean(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "session_id", "slot", "stage", "round", "attempt_number", name="uq_rejected_output"
        ),
    )
    op.create_index("ix_rejected_outputs_session_id", "rejected_outputs", ["session_id"])

    if op.get_bind().dialect.name == "postgresql":
        op.execute(sa.text('ALTER TABLE public."rejected_outputs" ENABLE ROW LEVEL SECURITY'))
        op.execute(
            sa.text(
                'REVOKE ALL PRIVILEGES ON TABLE public."rejected_outputs" '
                "FROM anon, authenticated, service_role"
            )
        )


DOWNGRADE_GUARD = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM rejected_outputs LIMIT 1) THEN
    RAISE EXCEPTION 'CONCLAVE-DOWNGRADE-REFUSED revision=20261206_0013 nonempty=rejected_outputs'
      USING ERRCODE = 'restrict_violation',
            HINT = 'Refused reviewer outputs are kept nowhere else.';
  END IF;
END $$
"""


class PopulatedRejectedOutputsError(RuntimeError):
    pass


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text("LOCK TABLE rejected_outputs IN ACCESS EXCLUSIVE MODE"))
        op.execute(sa.text(DOWNGRADE_GUARD))
    elif bind.execute(sa.text("SELECT 1 FROM rejected_outputs LIMIT 1")).first() is not None:
        raise PopulatedRejectedOutputsError(
            "CONCLAVE-DOWNGRADE-REFUSED revision=20261206_0013 nonempty=rejected_outputs"
        )
    op.drop_index("ix_rejected_outputs_session_id", table_name="rejected_outputs")
    op.drop_table("rejected_outputs")
