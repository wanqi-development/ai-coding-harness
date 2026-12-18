"""Durable resume submission and gateway-side delivery. No per-session timers."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.core.interrupts import InterruptConflict, InterruptExpired, InterruptNotFound
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao import interrupts as dao
from ai_coding_harness.db.dao.execution_runs import ACTIVE
from ai_coding_harness.db.models import AgentSession, ExecutionRun, TurnInterrupt
from ai_coding_harness.server import execution_lifecycle, job_delivery
from ai_coding_harness.server.distributed_runs import DistributedRunHub
from ai_coding_harness.server.runs import RunAccess

from . import service
from .schema import InterruptDecision

logger = logging.getLogger(__name__)


async def submit(
    db: AsyncSession,
    row: TurnInterrupt,
    decision: InterruptDecision,
    *,
    expired: bool = False,
) -> str:
    """Only the winning UPDATE may stage delivery and run the pre-commit hook."""
    execution_id = uuid4().hex
    submitted_id = await dao.submit_response(
        db,
        session_id=row.session_id,
        interrupt_id=row.id,
        resume_execution_id=execution_id,
        response=decision.response,
        on_expiry=expired,
    )

    if submitted_id is None:
        return await resolve_submission_conflict(db, row, decision)

    job_delivery.stage(
        db, execution_id=execution_id, session_id=row.session_id, thread_id=row.thread_id,
        run_id=row.run_id, execution_type="resume",
        payload={"interrupt_id": row.id, "decision": decision.decision},
    )

    await db.flush()
    if decision.on_accepted is not None:
        await decision.on_accepted()
    return execution_id


async def resolve_submission_conflict(
    db: AsyncSession,
    row: TurnInterrupt,
    decision: InterruptDecision,
) -> str:
    current = await dao.get_interrupt(
        db,
        session_id=row.session_id,
        interrupt_id=row.id,
        refresh=True,
    )

    if current is None:
        raise InterruptNotFound("中断不存在")

    if service.decision_for(current) == "expired":
        raise InterruptExpired("中断已过期")

    if current.resume_execution_id:
        if current.response == decision.response:
            return current.resume_execution_id

        raise InterruptConflict("中断已提交其他决定")

    if current.expires_at <= datetime.now(UTC):
        raise InterruptExpired("中断已过期")

    raise InterruptConflict("当前中断状态不允许恢复")


async def sweep(database: Database, runs: RunAccess) -> None:
    """Index scans only. No workspace or model initialization during expiry."""
    now = datetime.now(UTC)
    async with database.session() as db:
        due = (await db.execute(
            select(TurnInterrupt.session_id, TurnInterrupt.id)
            .join(AgentSession, AgentSession.id == TurnInterrupt.session_id)
            .where(
                AgentSession.status == "active", TurnInterrupt.status == "pending",
                TurnInterrupt.graph_interrupt_id.is_not(None), TurnInterrupt.expires_at <= now,
            )
            .order_by(TurnInterrupt.expires_at, TurnInterrupt.id).limit(100)
        )).all()
    for session_id, interrupt_id in due:
        try:
            async with database.session() as db:
                row = await service.get_request(db, session_id=session_id, interrupt_id=interrupt_id, lock=True)
                if row is None or row.status != "pending" or row.resume_execution_id:
                    continue
                await submit(db, row, InterruptDecision("expired", {"decision": "expired"}), expired=True)
        except Exception:
            logger.exception("中断超时处理失败 interrupt_id=%s", interrupt_id)
    await job_delivery.retry_due(database, runs)

    await execution_lifecycle.reconcile_abandoned(
        database, runs.has_execution_lease if isinstance(runs, DistributedRunHub) else None,
    )
    async with database.session() as db:
        unfinished = list(await db.scalars(
            select(TurnInterrupt)
            .join(ExecutionRun, ExecutionRun.id == TurnInterrupt.resume_execution_id)
            .where(
                ExecutionRun.session_id == TurnInterrupt.session_id,
                TurnInterrupt.status.in_(("submitted", "resuming")),
                ExecutionRun.status.not_in(ACTIVE),
            )
            .order_by(TurnInterrupt.submitted_at)
            .limit(100)
            .with_for_update(of=TurnInterrupt, skip_locked=True)
        ))
        for row in unfinished:
            await service.finish_request(db, row=row, failed=True)


@asynccontextmanager
async def delivery_loop(database: Database, runs: RunAccess):
    async def run():
        while True:
            try:
                await sweep(database, runs)
            except Exception:
                logger.exception("中断扫描失败，将在下次扫描时重试")
            await asyncio.sleep(3)

    task = asyncio.create_task(run(), name="interrupt-delivery")
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
