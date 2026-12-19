"""Persist worker outcomes and reconcile abandoned executions."""

import asyncio
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import (
    ExecutionStatus,
    transition,
)
from ai_coding_harness.db.models import AgentSession, ExecutionRun, TurnInterrupt
from ai_coding_harness.server.interrupts.service import finish_request
from ai_coding_harness.server.run_store import LeaseLost, RunLock


async def finish(
    db: AsyncSession, session_id: int, execution_id: str, status: ExecutionStatus,
    detail: dict[str, Any] | None = None,
    *, expected: tuple[ExecutionStatus, ...] = (ExecutionStatus.RUNNING,),
) -> bool:
    changed = await transition(
        db, execution_id=execution_id, session_id=session_id, expected=expected,
        status=status, finished_at=datetime.now(UTC), stop_detail=detail, job_payload=None, next_attempt_at=None,
    )
    if not changed:
        return False
    # The graph normally closes the original interrupt. Settle any remaining
    # open request if the worker exited before reaching that code.
    row = await db.scalar(select(TurnInterrupt).where(
        TurnInterrupt.session_id == session_id,
        TurnInterrupt.resume_execution_id == execution_id,
        TurnInterrupt.status.in_(("submitted", "resuming")),
    ).with_for_update())
    if row is not None:
        await finish_request(db, row=row, failed=True)
    return True


async def reconcile_abandoned(database: Database, lock: RunLock) -> None:
    """Only interrupt still-running rows after acquiring the worker's session lock."""
    cursor = None
    while True:
        query = (
            select(ExecutionRun.id, ExecutionRun.session_id, AgentSession.public_id)
            .join(AgentSession, AgentSession.id == ExecutionRun.session_id)
            .where(ExecutionRun.status == ExecutionStatus.RUNNING)
            .order_by(ExecutionRun.id).limit(100)
        )
        if cursor is not None:
            query = query.where(ExecutionRun.id > cursor)
        async with database.session() as db:
            candidates = (await db.execute(query)).all()
        for execution_id, session_id, public_id in candidates:
            lost = asyncio.Event()
            lease = await lock.acquire(str(public_id), on_lost=lost.set)
            if lease is None:
                continue
            try:
                async with database.session() as db:
                    if await finish(db, session_id, execution_id, ExecutionStatus.INTERRUPTED):
                        await lease.check()
                        if lost.is_set():
                            raise LeaseLost(execution_id)
            except LeaseLost:
                continue
            finally:
                await lease.release()
        if len(candidates) < 100:
            return
        cursor = candidates[-1].id
