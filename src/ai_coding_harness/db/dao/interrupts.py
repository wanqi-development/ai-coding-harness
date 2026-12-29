"""Transactional storage for interrupts. Callers own the transaction."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.core.interrupts import (
    InterruptConflict,
    InterruptKind,
    InterruptStatus,
)
from ai_coding_harness.db.models import TurnInterrupt

_OPEN_STATUSES = (InterruptStatus.PENDING, InterruptStatus.SUBMITTED, InterruptStatus.RESUMING)
_RESUME_OUTCOMES = (
    InterruptStatus.COMPLETED, InterruptStatus.FAILED, InterruptStatus.EXPIRED, InterruptStatus.CANCELLED,
)


async def create_or_get_interrupt(
    db: AsyncSession,
    *,
    session_id: int,
    run_id: str,
    execution_id: str,
    kind: InterruptKind,
    thread_id: str,
    request_hash: str,
    payload: dict[str, Any],
    expires_at: datetime,
    tool_call_id: str | None = None,
) -> TurnInterrupt:
    """Persist a business interrupt before the graph pauses. Tool replay reuses its ID."""
    created = await db.scalar(
        insert(TurnInterrupt)
        .values(
            id=str(uuid4()), session_id=session_id, run_id=run_id, execution_id=execution_id,
            kind=kind, thread_id=thread_id, request_hash=request_hash, payload=payload,
            expires_at=expires_at, tool_call_id=tool_call_id,
        )
        .on_conflict_do_nothing(constraint="interrupts_request_uq")
        .returning(TurnInterrupt)
    )
    if created is not None:
        return created
    existing = await find_interrupt(db, session_id=session_id, run_id=run_id, kind=kind, request_hash=request_hash)
    if existing is None:
        raise RuntimeError("Concurrent interrupt disappeared")
    return existing


async def find_interrupt(
    db: AsyncSession, *, session_id: int, run_id: str, kind: InterruptKind, request_hash: str,
) -> TurnInterrupt | None:
    return await db.scalar(
        select(TurnInterrupt).where(
            TurnInterrupt.session_id == session_id,
            TurnInterrupt.run_id == run_id,
            TurnInterrupt.kind == kind,
            TurnInterrupt.request_hash == request_hash,
        ).execution_options(populate_existing=True)
    )


async def get_interrupt(
    db: AsyncSession, *, session_id: int, interrupt_id: str, lock: bool = False, refresh: bool = True
) -> TurnInterrupt | None:
    query = select(TurnInterrupt).where(
        TurnInterrupt.session_id == session_id, TurnInterrupt.id == interrupt_id,
    )
    if lock:
        query = query.with_for_update()
    if lock or refresh:
        query = query.execution_options(populate_existing=True)
    return await db.scalar(query)


async def list_open_interrupts(db: AsyncSession, *, session_id: int) -> list[TurnInterrupt]:
    rows = await db.scalars(
        select(TurnInterrupt)
        .where(
            TurnInterrupt.session_id == session_id,
            TurnInterrupt.status.in_(_OPEN_STATUSES),
            TurnInterrupt.graph_interrupt_id.is_not(None),
        )
        .order_by(TurnInterrupt.created_at, TurnInterrupt.id)
    )
    return list(rows)


async def list_due_interrupts(
    db: AsyncSession, *, now: datetime, limit: int = 100,
) -> list[TurnInterrupt]:
    """Find paused interrupts due for expiry. Submission arbitrates competing callers."""
    rows = await db.scalars(
        select(TurnInterrupt)
        .where(
            TurnInterrupt.status == InterruptStatus.PENDING,
            TurnInterrupt.graph_interrupt_id.is_not(None),
            TurnInterrupt.expires_at <= now,
        )
        .order_by(TurnInterrupt.expires_at, TurnInterrupt.id)
        .limit(limit)
    )
    return list(rows)


async def bind_checkpoint(
    db: AsyncSession, *, session_id: int, interrupt_id: str, graph_interrupt_id: str,
    continuation: dict[str, Any],
) -> TurnInterrupt | None:
    """Make the interrupt visible only after its graph checkpoint is ready."""
    row = await get_interrupt(db, session_id=session_id, interrupt_id=interrupt_id, lock=True)
    if row is None:
        return None
    if (not graph_interrupt_id or row.graph_interrupt_id not in (None, graph_interrupt_id)
            or row.status != InterruptStatus.PENDING or row.resume_execution_id is not None
            or row.consumed_at is not None or row.completed_at is not None):
        raise InterruptConflict("中断已绑定其他检查点或已处理")
    if row.graph_interrupt_id is None:
        row.graph_interrupt_id = graph_interrupt_id
    else:
        previous = (row.continuation or {}).get("state") or {}
        state = continuation.get("state") or {}
        # A sibling may still be paused without its tool being invoked again.
        # Keep that approval's original checkout, including its pinned SHA.
        target = previous.get("task_context")
        if (previous.get("opened_task_id") != state.get("opened_task_id")
                or (state.get("task_context") is not None and state["task_context"] != target)):
            raise InterruptConflict("审批对应的任务或工作区已变化")
        if target is not None:
            continuation = {**continuation, "state": {**state, "task_context": target}}
        # Match JSONB's string keys and array representation of Python tuples.
        if row.continuation == json.loads(json.dumps(continuation)):
            return row
    row.continuation = continuation
    await db.flush()
    return row


async def submit_response(
    db: AsyncSession,
    *,
    session_id: int,
    interrupt_id: str,
    resume_execution_id: str,
    response: dict[str, Any],
    on_expiry: bool = False,
    accepted_at: datetime | None = None,
) -> str | None:
    accepted_at = accepted_at or datetime.now(UTC)
    expiry_condition = (
        TurnInterrupt.expires_at <= accepted_at
        if on_expiry
        else TurnInterrupt.expires_at > accepted_at
    )

    stmt = (
        update(TurnInterrupt)
        .where(
            TurnInterrupt.session_id == session_id,
            TurnInterrupt.id == interrupt_id,
            TurnInterrupt.status == InterruptStatus.PENDING,
            TurnInterrupt.resume_execution_id.is_(None),
            TurnInterrupt.graph_interrupt_id.is_not(None),
            TurnInterrupt.execution_id != resume_execution_id,
            expiry_condition,
        )
        .values(
            status=InterruptStatus.SUBMITTED,
            resume_execution_id=resume_execution_id,
            response=response,
            submitted_at=accepted_at,
        )
        .returning(TurnInterrupt.resume_execution_id)
    )

    return await db.scalar(stmt)


async def claim_resume(
    db: AsyncSession, *, session_id: int, interrupt_id: str, execution_id: str,
) -> TurnInterrupt | None:
    row = await get_interrupt(db, session_id=session_id, interrupt_id=interrupt_id, lock=True)
    if row is None or row.status != InterruptStatus.SUBMITTED or row.resume_execution_id != execution_id:
        return None
    row.status = InterruptStatus.RESUMING
    await db.flush()
    return row


async def finish_resume(
    db: AsyncSession, *, session_id: int, interrupt_id: str, execution_id: str, outcome: InterruptStatus,
) -> TurnInterrupt | None:
    """Record the outcome of the execution that claimed this interrupt."""
    if outcome not in _RESUME_OUTCOMES:
        raise ValueError("恢复结果必须是终态")
    row = await get_interrupt(db, session_id=session_id, interrupt_id=interrupt_id, lock=True)
    if row is None:
        return None
    if row.resume_execution_id != execution_id:
        raise InterruptConflict("恢复执行 ID 不匹配")
    if row.status == outcome:
        return row
    if row.status != InterruptStatus.RESUMING:
        raise InterruptConflict("中断当前状态无法完成恢复")
    row.status = outcome
    row.completed_at = datetime.now(UTC)
    await db.flush()
    return row


async def lock_git_approval(
    db: AsyncSession, *, session_id: int, interrupt_id: str, run_id: str, tool_call_id: str,
) -> TurnInterrupt | None:
    """Serialize the initial consumption and subsequent checks of this tool call."""
    return await db.scalar(
        select(TurnInterrupt).where(
            TurnInterrupt.session_id == session_id, TurnInterrupt.id == interrupt_id,
            TurnInterrupt.run_id == run_id, TurnInterrupt.tool_call_id == tool_call_id,
            TurnInterrupt.kind == InterruptKind.GIT_APPROVAL,
        ).with_for_update().execution_options(populate_existing=True)
    )


async def consume_response(
    db: AsyncSession, *, session_id: int, interrupt_id: str, decision: str, check_expiry: bool = True,
) -> bool:
    now = datetime.now(UTC)
    query = update(TurnInterrupt).where(
        TurnInterrupt.session_id == session_id, TurnInterrupt.id == interrupt_id,
        TurnInterrupt.status == InterruptStatus.RESUMING, TurnInterrupt.consumed_at.is_(None),
        TurnInterrupt.response["decision"].as_string() == decision,
    )
    if check_expiry:
        query = query.where(TurnInterrupt.expires_at > now)
    return (await db.scalar(query.values(consumed_at=now).returning(TurnInterrupt.id))) is not None
