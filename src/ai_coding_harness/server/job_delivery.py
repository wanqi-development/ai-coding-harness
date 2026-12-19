"""Durable gateway outbox for chat and resume jobs."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import ACTIVE, ExecutionStatus
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.run_queue import AgentJob, ChatJob, ResumeJob
from ai_coding_harness.server.run_store import RunInProgress

logger = logging.getLogger(__name__)


def stage(
    db: AsyncSession, *, execution_id: str, session_id: int, thread_id: str,
    run_id: str, execution_type: str, payload: dict[str, Any],
) -> None:
    now = datetime.now(UTC)
    db.add(ExecutionRun(
        id=execution_id, session_id=session_id, thread_id=thread_id, run_id=run_id,
        execution_type=execution_type, status=ExecutionStatus.QUEUING, created_at=now,
        job_payload=payload, next_attempt_at=now,
    ))


async def has_active_execution(db: AsyncSession, session_id: int) -> bool:
    return await db.scalar(
        select(ExecutionRun.id)
        .where(ExecutionRun.session_id == session_id, ExecutionRun.status.in_(ACTIVE))
        .limit(1)
    ) is not None


async def pending_execution(db: AsyncSession, session_id: int) -> str | None:
    return await db.scalar(
        select(ExecutionRun.id)
        .where(ExecutionRun.session_id == session_id, ExecutionRun.status == ExecutionStatus.QUEUING)
        .order_by(ExecutionRun.created_at, ExecutionRun.id)
        .limit(1)
    )


async def deliver(database: Database, runs: GatewayRunHub, execution_id: str, *, due_only: bool = False) -> bool:
    """Return whether delivery no longer needs to wait or retry.

    Background retries skip locked rows and treat them as still pending.
    """
    async with database.session() as db:
        item = await db.get(
            ExecutionRun, execution_id, with_for_update={"skip_locked": due_only},
        )
        if item is None:
            # With SKIP LOCKED a missing result may still be under delivery.
            return not due_only
        if item.status != ExecutionStatus.QUEUING:
            return True
        if due_only and (item.next_attempt_at is None or item.next_attempt_at > datetime.now(UTC)):
            return False
        owner = await db.get(AgentSession, item.session_id)
        if owner is None or owner.status != "active":
            item.status = ExecutionStatus.CANCELLED
            item.finished_at = datetime.now(UTC)
            item.job_payload = None
            item.next_attempt_at = None
            return True
        payload = dict(item.job_payload or {})
        actor_id = payload.pop("actor_id", owner.user_id)
        session_id = str(owner.public_id)
        job: AgentJob
        try:
            if item.execution_type == "chat":
                job = ChatJob(
                    session_id=session_id, actor_id=actor_id, run_id=item.run_id,
                    execution_id=item.id, **payload,
                )
            else:
                job = ResumeJob(
                    session_id=session_id, actor_id=actor_id, run_id=item.run_id,
                    execution_id=item.id, **payload,
                )
        except TypeError:
            logger.error("任务参数无效，停止投递 execution_id=%s", item.id)
            item.status = ExecutionStatus.FAILED
            item.finished_at = datetime.now(UTC)
            item.job_payload = item.next_attempt_at = None
            return True
        try:
            await runs.publish_job(job)
        except (RedisError, OSError, RunInProgress) as exc:
            if not isinstance(exc, RunInProgress):
                logger.warning("任务投递失败，将自动重试 execution_id=%s (%s)", item.id, type(exc).__name__)
            item.delivery_attempts += 1
            item.next_attempt_at = datetime.now(UTC) + timedelta(
                seconds=min(2 ** min(item.delivery_attempts, 6), 60),
            )
            return False
        item.status = ExecutionStatus.QUEUED
        item.job_payload = None
        item.next_attempt_at = None
        return True


async def retry_due(database: Database, runs: GatewayRunHub) -> None:
    async with database.session() as db:
        ready = list(await db.scalars(
            select(ExecutionRun.id)
            .where(
                ExecutionRun.status == ExecutionStatus.QUEUING,
                ExecutionRun.next_attempt_at <= datetime.now(UTC),
            )
            .order_by(ExecutionRun.next_attempt_at, ExecutionRun.id)
            .limit(100)
        ))
    for execution_id in ready:
        await deliver(database, runs, execution_id, due_only=True)
