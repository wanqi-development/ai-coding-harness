"""Scope work tasks to the user and repository.

Revision ID: 0c5f7b9d2e41
Revises: f1a2b3c4d5e6
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0c5f7b9d2e41"
down_revision: str | Sequence[str] | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("work_tasks", sa.Column("user_id", sa.BigInteger(), nullable=True))
    op.add_column("work_tasks", sa.Column("git_platform", sa.Text(), nullable=True))
    op.execute(
        """
        UPDATE work_tasks
        SET user_id = sessions.user_id, git_platform = sessions.git_platform
        FROM sessions
        WHERE work_tasks.session_id = sessions.id
        """
    )
    op.alter_column("work_tasks", "git_platform", nullable=False)
    op.create_foreign_key(
        "work_tasks_user_id_fkey",
        "work_tasks",
        "users",
        ["user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_index("work_tasks_session_status_idx", table_name="work_tasks")
    op.drop_column("work_tasks", "session_id")
    op.create_index(
        "work_tasks_user_repo_status_idx",
        "work_tasks",
        ["user_id", "git_platform", "owner", "repo", "status"],
    )


def downgrade() -> None:
    raise RuntimeError("Original work task session IDs were removed. Restore a pre-upgrade backup.")
