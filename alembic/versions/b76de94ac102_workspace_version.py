"""Fence unprepared pre-cutover repositories without touching workspace files."""

from alembic import op

revision = "b76de94ac102"
down_revision = "ea1f57bd6924"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE work_task_repositories ADD COLUMN workspace_version integer NOT NULL DEFAULT 1;
        UPDATE work_task_repositories SET workspace_version = 0 WHERE NOT prepared;
        ALTER TABLE work_task_repositories ADD CONSTRAINT work_task_repository_version_ck
            CHECK (workspace_version = 1 OR (workspace_version = 0 AND NOT prepared));
    """)


def downgrade():
    op.execute("ALTER TABLE work_task_repositories DROP COLUMN workspace_version")
