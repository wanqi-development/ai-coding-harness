"""Add the durable user interrupt table alongside legacy approvals."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "b60ad79e2f31"
down_revision = "91b2c0d8fa63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "interrupts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("session_id", sa.BigInteger(), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("execution_id", sa.String(64), nullable=False),
        sa.Column("resume_execution_id", sa.String(64)),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("thread_id", sa.String(255), nullable=False),
        sa.Column("graph_interrupt_id", sa.String(128)),
        sa.Column("tool_call_id", sa.String(128)),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("response", JSONB(none_as_null=True)),
        sa.Column("continuation", JSONB(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("session_id", "run_id", "kind", "request_hash", name="interrupts_request_uq"),
        sa.CheckConstraint(
            "kind IN ('git_approval', 'plan_close', 'skill_publish', 'command_environment')",
            name="interrupts_kind_ck",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'submitted', 'resuming', 'completed', 'failed', 'expired', 'cancelled')",
            name="interrupts_status_ck",
        ),
        sa.CheckConstraint(
            "resume_execution_id IS NULL OR resume_execution_id <> execution_id",
            name="interrupts_distinct_execution_ck",
        ),
    )
    op.create_index("interrupts_session_status_idx", "interrupts", ["session_id", "status", "created_at"])
    op.create_index("interrupts_status_expiry_idx", "interrupts", ["status", "expires_at"])


def downgrade() -> None:
    op.drop_table("interrupts")
