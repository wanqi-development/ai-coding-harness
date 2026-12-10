"""Add structured execution audit runs and events."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "b9a0e712d5fc"
down_revision = "65ce398b8f14"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(JSONB(), "postgresql")
    op.create_table(
        "execution_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "session_id",
            sa.BigInteger(),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("thread_id", sa.String(255), nullable=False),
        sa.Column("project", sa.String(255), nullable=False),
        sa.Column("intent", sa.String(64), nullable=False),
        sa.Column("task_id", sa.BigInteger()),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("stop_detail", json_type),
        sa.Column("dropped_events", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_execution_runs_chat", "execution_runs", ["session_id", "thread_id", "started_at", "id"]
    )
    op.create_table(
        "execution_events",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("execution_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delegation_id", sa.String(255)),
        sa.Column("parent_delegation_id", sa.String(255)),
        sa.Column("call_id", sa.String(255)),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("detail", json_type, nullable=False),
        sa.Column("full_content", sa.Text()),
    )
    op.create_index("ix_execution_events_run_id_order", "execution_events", ["run_id", "id"])
    op.create_index(
        "ix_execution_events_run_tool_order", "execution_events", ["run_id", "name", "id"]
    )


def downgrade() -> None:
    op.drop_table("execution_events")
    op.drop_table("execution_runs")
