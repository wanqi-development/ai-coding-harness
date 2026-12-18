"""Separate Agent worker process consuming Redis Stream jobs."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from copy import copy
from datetime import UTC, datetime

from redis.exceptions import AuthenticationError, AuthorizationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import (
    ACTIVE,
    WAITING,
    ExecutionStatus,
    transition,
)
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.observability.context import reset_session_id, set_session_id
from ai_coding_harness.server import execution_lifecycle
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.run_queue import AgentJob, RedisRunQueue, ResumeJob
from ai_coding_harness.server.run_store import LeaseLost, RunInProgress, RunLease
from ai_coding_harness.server.worker_runs import WorkerRunHub

logger = logging.getLogger(__name__)

WORKER_ERROR = "Agent worker 无法启动本轮，请稍后重试。"


class AgentWorker:
    def __init__(
        self,
        *,
        settings: Settings,
        runs: WorkerRunHub,
        queue: RedisRunQueue,
        session_loader,
        refresh_settings=None,
        database: Database | None = None,
    ) -> None:
        self._settings = settings
        self._runs = runs
        self._queue = queue
        self._load_session = session_loader
        self._refresh_settings = refresh_settings
        self._database = database
        self._refresh_lock = asyncio.Lock()
        self.consumer = (
            f"{socket.gethostname()}-{os.getpid()}-{id(self):x}"
        )

    async def run(self, stop: asyncio.Event) -> None:
        logger.info(
            "Agent worker 已启动：consumer=%s concurrency=%d",
            self.consumer,
            self._settings.agent_worker_concurrency,
        )
        slots = asyncio.Semaphore(self._settings.agent_worker_concurrency)
        tasks: set[asyncio.Task] = set()
        maximum = self._settings.worker_redis_retry_max_seconds
        initial = min(self._settings.worker_redis_retry_initial_seconds, maximum)
        delay = initial
        while not stop.is_set():
            await slots.acquire()
            if stop.is_set():
                slots.release()
                break
            try:
                job = await self._queue.claim(
                    consumer=self.consumer,
                    block_ms=max(1, int(self._settings.run_poll_interval_seconds * 1000)),
                )
            except (AuthenticationError, AuthorizationError):
                slots.release()
                raise
            except (RedisConnectionError, RedisTimeoutError):
                slots.release()
                logger.exception("Redis 领取任务失败，%.3f 秒后重试：consumer=%s", delay, self.consumer)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
                delay = min(delay * 2, maximum)
                continue
            except BaseException:
                slots.release()
                raise
            delay = initial
            if job is None:
                slots.release()
                continue
            task = asyncio.create_task(
                self._execute(job, slots),
                name=f"agent-job:{job.session_id}:{job.message_id}",
            )
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Agent worker 已停止：consumer=%s", self.consumer)

    async def _execute(self, job: AgentJob, slots: asyncio.Semaphore) -> None:
        session_token = set_session_id(job.session_id)
        heartbeat = asyncio.create_task(
            self._heartbeat(job.session_id),
            name=f"agent-job-heartbeat:{job.session_id}",
        )
        stream_args = {"run_id": job.execution_id} if job.execution_id else {}
        try:
            if self._database is not None:
                if await self._execute_durable(self._database, job):
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                    await self._queue.ack(
                        session_id=job.session_id, message_id=job.message_id, execution_id=job.execution_id,
                    )
                return
            if self._refresh_settings is not None:
                async with self._refresh_lock:
                    await self._refresh_settings()
            session = await self._load_session(job.session_id)
            if session is None:
                if isinstance(job, ResumeJob):
                    await self._runs.fail_resume_execution(job)
                await self._runs.fail_external_run(job.session_id, WORKER_ERROR, **stream_args)
                await self._queue.ack(
                    session_id=job.session_id,
                    message_id=job.message_id,
                )
                return
            if job.reclaimed and job.execution_id and await self._runs.is_output_interrupted(session, job.execution_id):
                await self._queue.ack(session_id=job.session_id, message_id=job.message_id)
                return
            try:
                if getattr(job, "actor_id", None) is not None:
                    session = copy(session)
                    session.request_actor_id = job.actor_id
                await self._runs.execute_job(session, job)
            except RunInProgress:
                logger.warning(
                    "重复 Agent job 遇到运行权占用，稍后重投：session=%s msg=%s",
                    job.session_id,
                    job.message_id,
                )
                return
            try:
                await self._runs.wait(job.session_id)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                # The run itself was cancelled by the user. The WorkerRunHub already
                # persisted the interrupted record; acknowledge the job so it
                # is not replayed.
            await self._queue.ack(
                session_id=job.session_id,
                message_id=job.message_id,
            )
        except asyncio.CancelledError:
            raise
        except (RedisConnectionError, RedisTimeoutError):
            # Leave the job pending. Redis recovery and stream reclaim retry
            # the same execution rather than losing its submitted decision.
            logger.exception("Redis 暂不可用，保留 Agent job 等待重领：session=%s", job.session_id)
        except Exception:
            logger.exception(
                "Agent job 执行失败：session=%s msg=%s",
                job.session_id,
                job.message_id,
            )
            if self._database is not None:
                # A database error or missing terminal commit leaves the entry
                # pending. Reclaim consults PostgreSQL again.
                return
            if isinstance(job, ResumeJob):
                await self._runs.fail_resume_execution(job)
            await self._runs.fail_external_run(job.session_id, WORKER_ERROR, **stream_args)
            await self._queue.ack(
                session_id=job.session_id,
                message_id=job.message_id,
            )
        finally:
            try:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            finally:
                reset_session_id(session_token)
                slots.release()

    async def _execute_durable(self, database: Database, job: AgentJob) -> bool:
        """Hold the lease through finalization. Lost ownership leaves the message pending."""
        if job.execution_id is None:
            return True
        task: asyncio.Task[bool] | None = None

        def on_lost() -> None:
            if task is not None:
                task.cancel()

        lease = await self._runs.execution_lock.acquire(job.session_id, on_lost=on_lost)
        if lease is None:
            return False
        try:
            task = asyncio.create_task(self._execute_owned(database, job, lease))
            return await task
        except LeaseLost:
            return False
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            return False
        finally:
            await lease.release()

    async def _execute_owned(self, database: Database, job: AgentJob, lease: RunLease) -> bool:
        execution_id = job.execution_id
        async with database.session() as db:
            owner = await db.scalar(select(AgentSession).where(AgentSession.public_id == job.session_id))
            row = await db.get(ExecutionRun, execution_id)
            if row is None and owner is not None and owner.status == "active" and isinstance(job, ResumeJob):
                interrupt = await interrupts.get_request(
                    db, session_id=owner.id, interrupt_id=job.interrupt_id, lock=True,
                )
                if (interrupt is not None and interrupt.resume_execution_id == execution_id
                        and interrupt.run_id == job.run_id and interrupts.matches_resume(interrupt, job.decision)):
                    if interrupt.status == "resuming":
                        await interrupts.finish_request(db, row=interrupt, failed=True)
                        await lease.check()
                        return True
                    # Pre-upgrade resume jobs can prove they never started using
                    # the persisted interrupt that owns this execution ID.
                    row = ExecutionRun(
                        id=execution_id, session_id=owner.id, thread_id=job.session_id, run_id=interrupt.run_id,
                        execution_type="resume", status=ExecutionStatus.QUEUED, created_at=datetime.now(UTC),
                    )
                    db.add(row)
            if owner is None or row is None or row.session_id != owner.id or row.run_id != job.run_id:
                logger.warning("忽略缺少匹配执行记录的任务 execution_id=%s", execution_id)
                return True
            session_id = owner.id
            if row.status not in ACTIVE:
                return True
            if row.status == ExecutionStatus.RUNNING or owner.status != "active":
                changed = await execution_lifecycle.finish(
                    db, session_id, execution_id, ExecutionStatus.INTERRUPTED, expected=(row.status,),
                )
                await lease.check()
                return changed
            claimed = await transition(
                db, execution_id=execution_id, session_id=session_id, expected=WAITING,
                status=ExecutionStatus.RUNNING, started_at=datetime.now(UTC),
                job_payload=None, next_attempt_at=None,
            )
            if not claimed:
                return False
            await lease.check()

        async def finalize(status, detail=None):
            async with database.session() as db:
                if not await execution_lifecycle.finish(db, session_id, execution_id, status, detail):
                    raise LeaseLost(execution_id)
                await lease.check()

        try:
            if self._refresh_settings is not None:
                async with self._refresh_lock:
                    await self._refresh_settings()
            session = await self._load_session(job.session_id)
            if session is None:
                await finalize(ExecutionStatus.FAILED)
                await self._runs.fail_external_run(job.session_id, WORKER_ERROR, run_id=execution_id)
                return True
            if job.actor_id is not None:
                session = copy(session)
                session.request_actor_id = job.actor_id
        except LeaseLost:
            raise
        except Exception as exc:
            logger.exception("Agent job 准备失败 execution_id=%s", execution_id)
            await finalize(ExecutionStatus.FAILED, {"error_type": type(exc).__name__})
            await self._runs.fail_external_run(job.session_id, WORKER_ERROR, run_id=execution_id)
            return True
        try:
            await lease.check()
            await self._runs.execute_job(session, job, finalize=finalize)
        except RunInProgress:
            async with database.session() as db:
                await transition(
                    db, execution_id=execution_id, session_id=session_id,
                    expected=(ExecutionStatus.RUNNING,), status=ExecutionStatus.QUEUED, started_at=None,
                )
                await lease.check()
            return False
        try:
            await self._runs.wait(job.session_id)
        except asyncio.CancelledError:
            await self._runs.cancel(job.session_id)
            await self._runs.wait(job.session_id)
            raise
        return True

    async def _heartbeat(self, session_id: str) -> None:
        while True:
            await asyncio.sleep(30)
            await self._queue.touch(session_id, consumer=self.consumer)


__all__ = ["AgentWorker"]
