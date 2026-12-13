"""Scope work tasks to an optional plan without changing legacy task rows."""

import sqlalchemy as sa
from alembic import op

revision = "7d6e15c04c8b"
down_revision = "4e2a97c5b681"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_tasks", sa.Column("plan_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "work_tasks_plan_id_fkey", "work_tasks", "plans", ["plan_id"], ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "work_tasks_plan_repo_idx", "work_tasks", ["plan_id", "git_platform", "owner", "repo"],
    )


def downgrade() -> None:
    op.drop_index("work_tasks_plan_repo_idx", table_name="work_tasks")
    op.drop_constraint("work_tasks_plan_id_fkey", "work_tasks", type_="foreignkey")
    op.drop_column("work_tasks", "plan_id")
