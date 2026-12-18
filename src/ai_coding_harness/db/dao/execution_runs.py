"""Compare-and-set transitions for physical executions."""

from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ai_coding_harness.db.models import ExecutionRun


class ExecutionStatus(StrEnum):
    QUEUING = "queuing"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


WAITING = (ExecutionStatus.QUEUING, ExecutionStatus.QUEUED)
ACTIVE = (*WAITING, ExecutionStatus.RUNNING)


async def try_session_execution_lock(db: AsyncSession | AsyncConnection, public_id: str) -> bool:
    return bool(await db.scalar(
        select(func.pg_try_advisory_xact_lock(func.hashtextextended(f"execution:{public_id}", 0)))
    ))


def matching_executions(identifier: UUID) -> ColumnElement[bool]:
    formats = (identifier.hex, str(identifier))
    return or_(ExecutionRun.run_id.in_(formats), ExecutionRun.id.in_(formats))


async def transition(
    db: AsyncSession,
    *,
    execution_id: str,
    session_id: int,
    expected: tuple[ExecutionStatus, ...],
    status: ExecutionStatus,
    **values: Any,
) -> bool:
    result = await db.scalar(
        update(ExecutionRun)
        .where(
            ExecutionRun.id == execution_id,
            ExecutionRun.session_id == session_id,
            ExecutionRun.status.in_(expected),
        )
        .values(status=status, **values)
        .returning(ExecutionRun.id)
    )
    return result is not None
