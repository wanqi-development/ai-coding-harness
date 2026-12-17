"""Durable resume submission and gateway-side delivery. No per-session timers."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.core.interrupts import InterruptConflict, InterruptExpired, InterruptNotFound
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao import interrupts as dao
from ai_coding_harness.db.models import AgentSession, InterruptDelivery, TurnInterrupt
from ai_coding_harness.server.runs import RunAccess, RunInProgress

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

    db.add(InterruptDelivery(
        execution_id=execution_id,
        session_id=row.session_id,
        interrupt_id=row.id,
        run_id=row.run_id,
        decision=decision.decision,
    ))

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


async def deliver(database: Database, runs: RunAccess, execution_id: str) -> bool:
    """Skip competing gateways. Keep the outbox row until Redis confirms publication."""
    async with database.session() as db:
        item = await db.scalar(select(InterruptDelivery).where(
            InterruptDelivery.execution_id == execution_id,
        ).with_for_update(skip_locked=True))
        if item is None:
            return await db.get(InterruptDelivery, execution_id) is None
        owner = await db.get(AgentSession, item.session_id)
        if owner is None or owner.status != "active":
            await db.delete(item)
            return False
        session = SimpleNamespace(public_id=str(owner.public_id), request_actor_id=owner.user_id)
        try:
            await runs.start_resume(
                session, interrupt_id=item.interrupt_id, decision=item.decision,
                logical_run_id=item.run_id, execution_id=item.execution_id,
            )
        except Exception as exc:
            if not isinstance(exc, RunInProgress):
                logger.exception("中断投递失败，将自动重试 execution_id=%s", item.execution_id)
            item.attempts += 1
            item.next_attempt_at = datetime.now(UTC) + timedelta(seconds=min(2 ** min(item.attempts, 6), 60))
            return False
        await db.delete(item)
        return True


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
    async with database.session() as db:
        ready = list(await db.scalars(
            select(InterruptDelivery.execution_id).where(InterruptDelivery.next_attempt_at <= datetime.now(UTC))
            .order_by(InterruptDelivery.next_attempt_at).limit(100)
        ))
    for execution_id in ready:
        await deliver(database, runs, execution_id)

    # A worker may finish its stream while the database is briefly unavailable.
    # Repair the terminal state without replaying the graph or its tools.
    async with database.session() as db:
        unfinished = list((await db.execute(
            select(TurnInterrupt.session_id, TurnInterrupt.id, TurnInterrupt.resume_execution_id,
                   AgentSession.public_id)
            .join(AgentSession, AgentSession.id == TurnInterrupt.session_id)
            .where(
                AgentSession.status == "active",
                TurnInterrupt.status.in_(("submitted", "resuming")),
                TurnInterrupt.resume_execution_id.is_not(None),
                ~select(InterruptDelivery.execution_id).where(
                    InterruptDelivery.execution_id == TurnInterrupt.resume_execution_id,
                ).exists(),
            ).order_by(TurnInterrupt.submitted_at).limit(100)
        )).all())
    for session_id, interrupt_id, execution_id, public_id in unfinished:
        try:
            if not await runs.has_run(str(public_id), execution_id):
                continue
            if not await runs.is_run_finished(str(public_id), execution_id):
                continue
            async with database.session() as db:
                row = await service.get_request(db, session_id=session_id, interrupt_id=interrupt_id, lock=True)
                if row is not None and row.resume_execution_id == execution_id:
                    await service.finish_request(db, row=row, failed=True)
        except Exception:
            logger.exception("中断收尾状态补偿失败 interrupt_id=%s", interrupt_id)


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
