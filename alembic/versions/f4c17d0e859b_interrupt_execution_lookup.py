"""Index the paused execution lookup used by reclaimed jobs."""

from alembic import op

revision = "f4c17d0e859b"
down_revision = "c58a3d1649bf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("interrupts_session_execution_idx", "interrupts", ["session_id", "execution_id"])


def downgrade() -> None:
    op.drop_index("interrupts_session_execution_idx", table_name="interrupts")
