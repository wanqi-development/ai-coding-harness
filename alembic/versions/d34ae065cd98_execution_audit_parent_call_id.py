"""Migrate execution audit events to call_id and parent_call_id."""

from ai_coding_harness.db.execution_audit_schema import BACKFILL_PARENT_CALLS
from alembic import op

revision = "d34ae065cd98"
down_revision = "b9a0e712d5fc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Some development databases ran the initial migration with the revised columns.
    op.execute("ALTER TABLE execution_events ADD COLUMN IF NOT EXISTS parent_call_id VARCHAR(255)")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = 'execution_events'::regclass
                  AND attname = 'delegation_id' AND NOT attisdropped
            ) THEN
                {BACKFILL_PARENT_CALLS};
                ALTER TABLE execution_events DROP COLUMN parent_delegation_id;
                ALTER TABLE execution_events DROP COLUMN delegation_id;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE execution_events ADD COLUMN delegation_id VARCHAR(255)")
    op.execute("ALTER TABLE execution_events ADD COLUMN parent_delegation_id VARCHAR(255)")
    op.execute("""
        UPDATE execution_events
        SET delegation_id = CASE WHEN kind = 'tool' AND name = 'task'
                                 THEN call_id ELSE parent_call_id END,
            parent_delegation_id = CASE WHEN kind = 'tool' AND name = 'task'
                                        THEN parent_call_id END
    """)
    op.execute("ALTER TABLE execution_events DROP COLUMN parent_call_id")
