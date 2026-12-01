"""Journal every provider attempt before it can leave, completed with its outcome.

Revision ID: 20261202_0012
Revises: 20260728_0011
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


def downgrade() -> None:
    op.drop_index("ix_provider_calls_session_id", table_name="provider_calls")
    op.drop_table("provider_calls")
