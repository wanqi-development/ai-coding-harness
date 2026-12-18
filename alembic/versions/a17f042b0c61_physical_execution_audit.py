"""Track physical executions and preserve existing audit history."""

import sqlalchemy as sa

from alembic import op

revision = "a17f042b0c61"
down_revision = "e307c8a9156b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("execution_runs", sa.Column("run_id", sa.String(64)))
    op.add_column("execution_runs", sa.Column("execution_type", sa.String(24)))
    op.add_column("execution_runs", sa.Column("created_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE execution_runs SET run_id = id, execution_type = 'legacy', created_at = started_at")
    for column in ("run_id", "execution_type", "created_at"):
        op.alter_column("execution_runs", column, nullable=False)
    for column in ("project", "intent", "started_at"):
        op.alter_column("execution_runs", column, nullable=True)
    op.create_index(
        "ix_execution_runs_chat_run", "execution_runs",
        ["session_id", "thread_id", "run_id", "created_at", "id"],
    )
    op.alter_column("execution_events", "run_id", new_column_name="execution_id")


def downgrade() -> None:
    op.alter_column("execution_events", "execution_id", new_column_name="run_id")
    op.drop_index("ix_execution_runs_chat_run", table_name="execution_runs")
    op.execute(
        "UPDATE execution_runs SET project = COALESCE(project, ''), intent = COALESCE(intent, ''), "
        "started_at = COALESCE(started_at, created_at)"
    )
    for column in ("project", "intent", "started_at"):
        op.alter_column("execution_runs", column, nullable=False)
    for column in ("created_at", "execution_type", "run_id"):
        op.drop_column("execution_runs", column)
