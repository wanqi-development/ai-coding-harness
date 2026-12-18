"""Read-only QA tools for execution audit evidence from the current chat."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import matching_executions
from ai_coding_harness.db.execution_summary import event_header, summarize_execution
from ai_coding_harness.db.models import ExecutionEvent, ExecutionRun
from ai_coding_harness.observability.execution_audit import current_recorder
from ai_coding_harness.tools.execution_checkpoints import build_execution_checkpoint_tool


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
        "run_id": row.run_id,
        "execution_id": row.id,
        "execution_type": row.execution_type,
        "project": row.project,
        "task_id": row.task_id,
        "intent": row.intent,
        "status": row.status,
        "started_at": _date(row.started_at),
        "finished_at": _date(row.finished_at),
        "stop_detail": row.stop_detail,
        "dropped_events": row.dropped_events,
    }


def build_execution_audit_tools(
    database: Database,
    *,
    session_id: int,
    thread_id: str,
    checkpointer: BaseCheckpointSaver | None = None,
) -> list[BaseTool]:
    scope = (ExecutionRun.session_id == session_id, ExecutionRun.thread_id == thread_id)
    headers = select(ExecutionEvent, ExecutionEvent.full_content.is_not(None))
    unavailable = {"error": "未找到当前会话可查看的执行记录。"}

    @tool(args_schema=RunListArgs)
    async def list_execution_runs(limit: int = 10, offset: int = 0) -> dict[str, Any]:
        """Find a previous run in this chat before diagnosing its errors or tool calls."""
        ranked = select(
            ExecutionRun.id,
            func.row_number().over(
                partition_by=ExecutionRun.run_id,
                order_by=(ExecutionRun.created_at.desc(), ExecutionRun.id.desc()),
            ).label("rank"),
        ).where(*scope)
        if audit := current_recorder():
            ranked = ranked.where(ExecutionRun.run_id != audit.logical_run_id)
        latest = ranked.subquery()
        statement = (
            select(ExecutionRun).join(latest, latest.c.id == ExecutionRun.id)
            .where(latest.c.rank == 1)
            .order_by(ExecutionRun.created_at.desc(), ExecutionRun.id.desc())
        )
        async with database.session() as db:
            rows = list(await db.scalars(statement.offset(offset).limit(limit + 1)))
            return {
                "runs": [_run(row) for row in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None,
            }

    @tool(args_schema=RunSummaryArgs)
    async def get_execution_summary(run_id: UUID) -> dict[str, Any]:
        """Summarize one execution by Agent, delegation, operation and outcome."""
        matches = (*scope, matching_executions(run_id))
        async with database.session() as db:
            runs = list(await db.scalars(
                select(ExecutionRun).where(*matches).order_by(ExecutionRun.created_at, ExecutionRun.id)
            ))
            if not runs:
                return unavailable
            run = runs[-1]
            result = {"run": _run(run), "executions": [_run(item) for item in runs]}
            if any(item.finished_at is None for item in runs):
                return {**result, "summary_status": "pending"}
            executions = select(ExecutionRun.id).where(*matches)
            if len(runs) == 1:
                if run.summary is None:
                    run.summary = await summarize_execution(db, executions)
                summary = run.summary
            else:
                summary = await summarize_execution(db, executions)
            return {**result, "summary_status": "ready", **summary}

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
        event = ExecutionEvent
        executions = select(ExecutionRun.id).where(*scope, matching_executions(run_id))
        async with database.session() as db:
            if await db.scalar(executions.limit(1)) is None:
                return unavailable
            if event_id is not None:
                row = (
                    await db.execute(headers.where(event.execution_id.in_(executions), event.id == event_id))
                ).one_or_none()
                if row is None:
                    return unavailable
                item, has_content = row
                content = (
                    await db.scalar(
                        select(func.substr(event.full_content, content_offset + 1, 4_001)).where(
                            event.execution_id.in_(executions), event.id == event_id
                        )
                    )
                    if has_content
                    else None
                )
                end = content_offset + 4_000
                return {
                    "event": event_header(item, has_content),
                    "content": content[:4_000] if content is not None else None,
                    "next_content_offset": end
                    if content is not None and len(content) > 4_000
                    else None,
                }
            statement = headers.where(event.execution_id.in_(executions), event.id > after_id)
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
                "events": [event_header(row, has_content) for row, has_content in rows[:limit]],
                "next_after_id": rows[limit - 1][0].id if len(rows) > limit else None,
            }

    tools = [list_execution_runs, get_execution_summary, list_execution_events]
    if checkpointer is not None:
        tools.append(build_execution_checkpoint_tool(database, checkpointer, session_id, thread_id))
    return tools
