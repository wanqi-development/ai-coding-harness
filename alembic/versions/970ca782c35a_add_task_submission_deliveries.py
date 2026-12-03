"""Persist review and acceptance state for each coding candidate."""

import sqlalchemy as sa

from alembic import op

revision = "970ca782c35a"
down_revision = ("15bf534e0c83", "6b093e3a274c")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "task_submission_deliveries",
        sa.Column("submission_id", sa.BigInteger(), nullable=False),
        sa.Column("base_sha", sa.Text(), nullable=False),
        sa.Column("code_digest", sa.String(64), nullable=False),
        sa.Column("change_kind", sa.String(12), nullable=False),
        sa.Column("review_id", sa.BigInteger(), nullable=True),
        sa.Column("review_waiver", sa.Text(), server_default="", nullable=False),
        sa.Column("accepted_by", sa.BigInteger(), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pr_authorization", sa.Text(), server_default="", nullable=False),
        sa.ForeignKeyConstraint(["submission_id"], ["task_submissions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["review_id"], ["reviews.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["accepted_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("submission_id"),
    )
    op.create_index("task_delivery_code_idx", "task_submission_deliveries", ["code_digest"])


def downgrade() -> None:
    op.drop_table("task_submission_deliveries")
