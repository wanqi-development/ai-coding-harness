"""Persist the baseline for a plan's Git worktree."""

import sqlalchemy as sa
from alembic import op

revision = "734b6ea720e1"
down_revision = "ac706f5d2e13"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plan_checkouts",
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("plans.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("session_repo_id", sa.BigInteger(), sa.ForeignKey(
            "session_repositories.id", deferrable=True, initially="DEFERRED",
        ), primary_key=True),
        sa.Column("base_ref", sa.Text(), nullable=False),
        sa.Column("base_commit", sa.String(64), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("plan_checkouts")
