"""Pin a plan step to the repository binding owned by its session."""

import sqlalchemy as sa
from alembic import op

revision = "ac706f5d2e13"
down_revision = "19f4c7e526a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("plan_steps", sa.Column("session_repo_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "plan_steps_session_repo_id_fkey", "plan_steps", "session_repositories",
        ["session_repo_id"], ["id"], deferrable=True, initially="DEFERRED",
    )
    op.create_index("ix_plan_steps_session_repo_id", "plan_steps", ["session_repo_id"])
    op.execute("""
        UPDATE plan_steps AS step
        SET session_repo_id = binding.id
        FROM plans AS plan JOIN session_repositories AS binding
          ON binding.session_id = plan.session_id AND binding.is_primary
        WHERE step.plan_id = plan.id
    """)


def downgrade() -> None:
    op.drop_index("ix_plan_steps_session_repo_id", table_name="plan_steps")
    op.drop_constraint("plan_steps_session_repo_id_fkey", "plan_steps", type_="foreignkey")
    op.drop_column("plan_steps", "session_repo_id")
