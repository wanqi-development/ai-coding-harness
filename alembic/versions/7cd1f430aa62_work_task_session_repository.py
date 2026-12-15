"""Associate tasks with their creating session's repository binding."""

import logging

import sqlalchemy as sa
from alembic import op

revision = "7cd1f430aa62"
down_revision = "3ae42c7b91fd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Inline references work on PostgreSQL and SQLite without rebuilding work_tasks.
    op.execute("""
        ALTER TABLE work_tasks ADD COLUMN session_repo_id BIGINT
        REFERENCES session_repositories(id) ON DELETE SET NULL
    """)
    op.execute("""
        WITH resolved AS (
            SELECT t.id, min(b.session_id) AS session_id, min(b.id) AS binding_id
            FROM work_tasks t
            LEFT JOIN plans p ON p.id = t.plan_id
            JOIN sessions s ON s.id = coalesce(t.session_id, p.session_id) AND s.user_id = t.user_id
            JOIN session_repositories b ON b.session_id = s.id
            JOIN repository_identities r ON r.id = b.repository_id
                AND r.platform = lower(t.git_platform)
                AND r.owner_key = lower(t.owner) AND r.name_key = lower(t.repo)
            WHERE t.plan_id IS NULL OR (
                p.session_id = s.id AND EXISTS (
                    SELECT 1 FROM plan_repositories pr
                    WHERE pr.plan_id = t.plan_id AND pr.session_repo_id = b.id
                )
            )
            GROUP BY t.id HAVING count(*) = 1
        )
        UPDATE work_tasks AS t
        SET session_repo_id = resolved.binding_id, session_id = resolved.session_id
        FROM resolved WHERE t.id = resolved.id
    """)
    op.create_index("ix_work_tasks_session_repo_id", "work_tasks", ["session_repo_id"])
    rows = op.get_bind().execute(sa.text(
        "SELECT id FROM work_tasks WHERE session_repo_id IS NULL ORDER BY id"
    )).scalars()
    for ids in rows.partitions(100):
        logging.getLogger("alembic.runtime.migration").warning(
            "Retained work tasks without a unique session repository: %s", list(ids)
        )


def downgrade() -> None:
    op.drop_index("ix_work_tasks_session_repo_id", table_name="work_tasks")
    op.drop_column("work_tasks", "session_repo_id")
