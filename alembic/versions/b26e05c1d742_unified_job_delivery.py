"""Use physical execution records for reliable chat and resume delivery."""

import sqlalchemy as sa

from alembic import op

revision = "b26e05c1d742"
down_revision = "a17f042b0c61"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("execution_runs", sa.Column("job_payload", sa.JSON().with_variant(
        sa.dialects.postgresql.JSONB(), "postgresql",
    )))
    op.add_column("execution_runs", sa.Column("delivery_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("execution_runs", sa.Column("next_attempt_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_execution_runs_delivery_due", "execution_runs", ["next_attempt_at", "id"],
        postgresql_where=sa.text("status = 'queuing'"),
    )
    op.execute("""
        INSERT INTO execution_runs (
            id, session_id, thread_id, run_id, execution_type, status, created_at,
            dropped_events, job_payload, delivery_attempts, next_attempt_at
        )
        SELECT d.execution_id, d.session_id, CAST(s.public_id AS text), d.run_id, 'resume', 'queuing',
               COALESCE(i.submitted_at, d.next_attempt_at), 0,
               jsonb_build_object('interrupt_id', d.interrupt_id, 'decision', d.decision),
               d.attempts, d.next_attempt_at
        FROM interrupt_deliveries d
        JOIN sessions s ON s.id = d.session_id
        LEFT JOIN interrupts i ON i.id = d.interrupt_id AND i.session_id = d.session_id
        ON CONFLICT (id) DO NOTHING
    """)
    op.drop_table("interrupt_deliveries")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM execution_runs WHERE status = 'queuing' AND execution_type = 'chat'
            ) THEN RAISE EXCEPTION 'Drain pending chat deliveries before downgrading';
            END IF;
        END $$;
    """)
    op.create_table(
        "interrupt_deliveries",
        sa.Column("execution_id", sa.String(32), primary_key=True),
        sa.Column("session_id", sa.BigInteger(), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("interrupt_id", sa.String(36), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(128), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("session_id", "interrupt_id", name="interrupt_deliveries_request_uq"),
    )
    op.create_index("interrupt_deliveries_due_idx", "interrupt_deliveries", ["next_attempt_at"])
    op.execute("""
        INSERT INTO interrupt_deliveries (execution_id, session_id, interrupt_id, run_id, decision, attempts, next_attempt_at)
        SELECT id, session_id, job_payload->>'interrupt_id', run_id, job_payload->>'decision',
               delivery_attempts, next_attempt_at
        FROM execution_runs WHERE status = 'queuing' AND execution_type = 'resume'
    """)
    op.execute("DELETE FROM execution_runs WHERE status = 'queuing' AND execution_type = 'resume'")
    op.drop_index("ix_execution_runs_delivery_due", table_name="execution_runs")
    for column in ("next_attempt_at", "delivery_attempts", "job_payload"):
        op.drop_column("execution_runs", column)
