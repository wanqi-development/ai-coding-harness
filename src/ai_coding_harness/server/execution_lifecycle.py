"""Persist worker outcomes and reconcile abandoned executions."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, cast, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import (
    ACTIVE,
    ExecutionStatus,
    transition,
    try_session_execution_lock,
)
from ai_coding_harness.db.models import AgentSession, ExecutionRun, TurnInterrupt
from ai_coding_harness.server.interrupts.service import finish_request


async def finish(
    db: AsyncSession, session_id: int, execution_id: str, status: ExecutionStatus,
    detail: dict[str, Any] | None = None,
) -> None:
    await transition(
        db, execution_id=execution_id, session_id=session_id, expected=ACTIVE,
        status=status, finished_at=datetime.now(UTC), stop_detail=detail, job_payload=None, next_attempt_at=None,
    )
    # The graph normally closes the original interrupt. Settle any remaining
    # open request if the worker exited before reaching that code.
    row = await db.scalar(select(TurnInterrupt).where(
        TurnInterrupt.session_id == session_id,
        TurnInterrupt.resume_execution_id == execution_id,
        TurnInterrupt.status.in_(("submitted", "resuming")),
    ).with_for_update())
    if row is not None:
        await finish_request(db, row=row, failed=True)


async def reconcile_abandoned(
    database: Database, has_lease: Callable[[str], Awaitable[bool]] | None = None,
) -> None:
    """A running execution whose worker lost its database lock must not replay."""
    async with database.session() as db:
        abandoned = (await db.execute(select(ExecutionRun.id, ExecutionRun.session_id, AgentSession.public_id)
            .join(AgentSession, AgentSession.id == ExecutionRun.session_id)
            .where(
                ExecutionRun.status == ExecutionStatus.RUNNING,
                func_lock_available(),
            ).limit(100))).all()
    for execution_id, session_id, public_id in abandoned:
        async with database.session() as db:
            if await try_session_execution_lock(db, str(public_id)) and (
                has_lease is None or not await has_lease(str(public_id))
            ):
                await finish(db, session_id, execution_id, ExecutionStatus.INTERRUPTED)


def func_lock_available():
    # The transaction releases these probe locks before reconciliation. Each
    # candidate is locked again before changing any data.
    return func.pg_try_advisory_xact_lock(
        func.hashtextextended(literal("execution:") + cast(AgentSession.public_id, String), 0)
    )
