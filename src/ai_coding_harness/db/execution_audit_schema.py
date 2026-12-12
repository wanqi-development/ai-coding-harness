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
