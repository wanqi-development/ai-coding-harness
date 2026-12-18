"""Transactional outbox for interrupt recovery."""

import sqlalchemy as sa

from alembic import op

revision = "da921bf4ae65"
down_revision = "f4c17d0e859b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "interrupt_deliveries",
        sa.Column("execution_id", sa.String(32), primary_key=True),
        sa.Column("session_id", sa.BigInteger(), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("interrupt_id", sa.String(36), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(128), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("session_id", "interrupt_id", name="interrupt_deliveries_request_uq"),
    )
    op.create_index("interrupt_deliveries_due_idx", "interrupt_deliveries", ["next_attempt_at"])


def downgrade() -> None:
    op.drop_table("interrupt_deliveries")
