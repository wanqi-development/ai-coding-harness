"""Build persisted execution statistics."""

from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import ExecutionEvent


def event_header(row: ExecutionEvent, has_content: bool) -> dict[str, Any]:
    return {
        "event_id": row.id,
        "execution_id": row.execution_id,
        "at": row.occurred_at.isoformat(),
        "actor": row.actor,
        "kind": row.kind,
        "name": row.name,
        "status": row.status,
        "duration_ms": row.duration_ms,
        "call_id": row.call_id,
        "parent_call_id": row.parent_call_id,
        "detail": row.detail,
        "has_content": has_content,
    }


async def summarize_execution(db: AsyncSession, executions: Select) -> dict[str, Any]:
    headers = select(ExecutionEvent, ExecutionEvent.full_content.is_not(None))
    event = ExecutionEvent
    keys = (event.actor, event.parent_call_id, event.kind, event.status)
    grouped = (
        select(*keys, func.count())
        .where(event.execution_id.in_(executions), event.status != "started")
        .group_by(*keys)
        .order_by(*keys)
    )
    counts = [
        {
            "actor": actor,
            "parent_call_id": parent_call_id,
            "kind": kind,
            "status": status,
            "count": count,
        }
        for actor, parent_call_id, kind, status, count in await db.execute(
            grouped.limit(201)
        )
    ]
    failures = await db.execute(
        headers.where(
            event.execution_id.in_(executions),
            event.status.in_(("blocked", "rejected", "error", "failed")),
        )
        .order_by(event.id.desc())
        .limit(8)
    )
    tools = await db.execute(
        select(event.name, func.count().label("calls"))
        .where(
            event.execution_id.in_(executions),
            event.kind == "tool",
            event.status != "started",
        )
        .group_by(event.name)
        .order_by(func.count().desc(), event.name)
        .limit(12)
    )
    return {
        "counts": counts[:200],
        "counts_truncated": len(counts) > 200,
        "top_tools": [{"name": name, "count": count} for name, count in tools],
        "recent_failures": [event_header(row, has_content) for row, has_content in failures],
    }
