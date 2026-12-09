"""Repair the first execution audit schema without losing call relationships."""

BACKFILL_PARENT_CALLS = """
UPDATE execution_events
SET parent_call_id = COALESCE(
        parent_call_id,
        CASE WHEN (kind = 'tool' AND name = 'task') OR call_id = delegation_id
             THEN parent_delegation_id
             ELSE delegation_id END
    ),
    call_id = CASE WHEN kind = 'tool' AND name = 'task'
                   THEN COALESCE(call_id, delegation_id)
                   ELSE call_id END
"""


def upgrade_sqlite_audit_links(connection) -> None:
    """Called inside standalone schema reconciliation's write transaction."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(execution_events)")}
    if not {"delegation_id", "parent_delegation_id"}.issubset(columns):
        return
    if "parent_call_id" not in columns:
        connection.execute("ALTER TABLE execution_events ADD COLUMN parent_call_id VARCHAR(255)")
    connection.execute(BACKFILL_PARENT_CALLS)
    connection.execute("ALTER TABLE execution_events DROP COLUMN parent_delegation_id")
    connection.execute("ALTER TABLE execution_events DROP COLUMN delegation_id")
