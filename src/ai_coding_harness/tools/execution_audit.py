"""Read-only QA tools for execution audit evidence from the current chat."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from ai_coding_harness.db import Database
from ai_coding_harness.db.models import ExecutionEvent, ExecutionRun
from ai_coding_harness.observability.execution_audit import current_recorder


class RunListArgs(BaseModel):
    limit: int = Field(default=10, ge=1, le=25, description="Maximum number of runs to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="Number of recent runs to skip.")


class RunSummaryArgs(BaseModel):
    run_id: UUID = Field(description="Execution run ID from list_execution_runs.")


class EventListArgs(RunSummaryArgs):
    kind: Literal["agent", "model", "tool", "decision"] | None = Field(
        default=None, description="Filter by evidence category."
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Exact tool, model or decision name.",
    )
    parent_call_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Filter to a parent tool call and its direct child events.",
    )
    status: str | None = Field(
        default=None,
        min_length=1,
        max_length=24,
        description="Exact event status from execution audit evidence.",
    )
    after_id: int = Field(
        default=0, ge=0, description="Return events with IDs greater than this cursor."
    )
    limit: int = Field(
        default=15, ge=1, le=25, description="Maximum number of event headers to return."
    )
    event_id: int | None = Field(
        default=None,
        ge=1,
        description="Read one event and its retained content instead of listing events.",
    )
    content_offset: int = Field(
        default=0, ge=0, description="Character cursor for an event's retained JSON content."
    )


def _date(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _run(row: ExecutionRun) -> dict[str, Any]:
    return {
        "run_id": row.id,
        "project": row.project,
        "task_id": row.task_id,
        "intent": row.intent,
        "status": row.status,
        "started_at": _date(row.started_at),
        "finished_at": _date(row.finished_at),
        "stop_detail": row.stop_detail,
        "dropped_events": row.dropped_events,
    }


def _event(row: ExecutionEvent, has_content: bool) -> dict[str, Any]:
    return {
        "event_id": row.id,
        "at": _date(row.occurred_at),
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


def build_execution_audit_tools(
    database: Database,
    *,
    session_id: int,
    thread_id: str,
) -> list[BaseTool]:
    scope = (ExecutionRun.session_id == session_id, ExecutionRun.thread_id == thread_id)
    headers = select(ExecutionEvent, ExecutionEvent.full_content.is_not(None))
    unavailable = {"error": "未找到当前会话可查看的执行记录。"}

    @tool(args_schema=RunListArgs)
    async def list_execution_runs(limit: int = 10, offset: int = 0) -> dict[str, Any]:
        """List recent audited executions in the current chat."""
        statement = select(ExecutionRun).where(*scope)
        if audit := current_recorder():
            statement = statement.where(ExecutionRun.id != audit.run_id)
        statement = statement.order_by(ExecutionRun.started_at.desc(), ExecutionRun.id.desc())
        async with database.session() as db:
            rows = list(await db.scalars(statement.offset(offset).limit(limit + 1)))
            return {
                "runs": [_run(row) for row in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None,
            }

    @tool(args_schema=RunSummaryArgs)
    async def get_execution_summary(run_id: UUID) -> dict[str, Any]:
        """Summarize one execution by Agent, delegation, operation and outcome."""
        key = str(run_id)
        async with database.session() as db:
            run = await db.scalar(select(ExecutionRun).where(*scope, ExecutionRun.id == key))
            if run is None:
                return unavailable
            event = ExecutionEvent
            keys = (event.actor, event.parent_call_id, event.kind, event.status)
            grouped = (
                select(*keys, func.count())
                .where(event.run_id == key, event.status != "started")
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
                    event.run_id == key,
                    event.status.in_(("blocked", "rejected", "error", "failed")),
                )
                .order_by(event.id.desc())
                .limit(8)
            )
            tools = await db.execute(
                select(event.name, func.count().label("calls"))
                .where(
                    event.run_id == key,
                    event.kind == "tool",
                    event.status != "started",
                )
                .group_by(event.name)
                .order_by(func.count().desc(), event.name)
                .limit(12)
            )
            return {
                "run": _run(run),
                "counts": counts[:200],
                "counts_truncated": len(counts) > 200,
                "top_tools": [{"name": name, "count": count} for name, count in tools],
                "recent_failures": [_event(row, has_content) for row, has_content in failures],
            }

    @tool(args_schema=EventListArgs)
    async def list_execution_events(
        run_id: UUID,
        kind: str | None = None,
        name: str | None = None,
        parent_call_id: str | None = None,
        status: str | None = None,
        after_id: int = 0,
        limit: int = 15,
        event_id: int | None = None,
        content_offset: int = 0,
    ) -> dict[str, Any]:
        """Find execution evidence or page through the retained content of a specific event."""
        key = str(run_id)
        event = ExecutionEvent
        async with database.session() as db:
            if (
                await db.scalar(select(ExecutionRun.id).where(*scope, ExecutionRun.id == key))
                is None
            ):
                return unavailable
            if event_id is not None:
                row = (
                    await db.execute(headers.where(event.run_id == key, event.id == event_id))
                ).one_or_none()
                if row is None:
                    return unavailable
                item, has_content = row
                content = (
                    await db.scalar(
                        select(func.substr(event.full_content, content_offset + 1, 4_001)).where(
                            event.run_id == key, event.id == event_id
                        )
                    )
                    if has_content
                    else None
                )
                end = content_offset + 4_000
                return {
                    "event": _event(item, has_content),
                    "content": content[:4_000] if content is not None else None,
                    "next_content_offset": end
                    if content is not None and len(content) > 4_000
                    else None,
                }
            statement = headers.where(event.run_id == key, event.id > after_id)
            for column, value in (
                (event.kind, kind),
                (event.name, name),
                (event.status, status),
            ):
                if value is not None:
                    statement = statement.where(column == value)
            if parent_call_id is not None:
                statement = statement.where(
                    or_(
                        event.parent_call_id == parent_call_id,
                        event.call_id == parent_call_id,
                    )
                )
            rows = (await db.execute(statement.order_by(event.id).limit(limit + 1))).all()
            return {
                "events": [_event(row, has_content) for row, has_content in rows[:limit]],
                "next_after_id": rows[limit - 1][0].id if len(rows) > limit else None,
            }

    return [list_execution_runs, get_execution_summary, list_execution_events]
