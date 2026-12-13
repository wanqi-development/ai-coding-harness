"""Persist conversation ancestry and the creating session of code tasks."""

import sqlalchemy as sa
from alembic import op

revision = "bd971ae30c84"
down_revision = "a12c659e483b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, field in (("sessions", "parent_session_id"), ("work_tasks", "session_id")):
        op.add_column(table, sa.Column(field, sa.BigInteger(), nullable=True))
        op.create_foreign_key(f"{table}_{field}_fkey", table, "sessions", [field], ["id"], ondelete="SET NULL")
        op.create_index(f"ix_{table}_{field}", table, [field])
    op.add_column("sessions", sa.Column("fork_record_id", sa.BigInteger(), nullable=True))
    op.add_column("sessions", sa.Column("fork_checkpoint_id", sa.Text(), nullable=True))
    op.execute("""
        UPDATE work_tasks AS task
        SET session_id = evidence.session_id
        FROM (
            SELECT task_id, min(session_id) AS session_id
            FROM execution_runs WHERE task_id IS NOT NULL
            GROUP BY task_id HAVING count(DISTINCT session_id) = 1
        ) AS evidence
        WHERE task.id = evidence.task_id AND task.session_id IS NULL
          AND EXISTS (
              SELECT 1 FROM sessions
              WHERE id = evidence.session_id AND user_id = task.user_id
          )
    """)


def downgrade() -> None:
    op.drop_column("sessions", "fork_checkpoint_id")
    op.drop_column("sessions", "fork_record_id")
    for table, field in (("work_tasks", "session_id"), ("sessions", "parent_session_id")):
        op.drop_index(f"ix_{table}_{field}", table_name=table)
        op.drop_constraint(f"{table}_{field}_fkey", table, type_="foreignkey")
        op.drop_column(table, field)
