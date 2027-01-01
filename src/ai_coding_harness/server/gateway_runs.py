"""Gateway task delivery, execution status, and output replay."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import ACTIVE
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server.run_queue import AgentJob, RedisRunQueue
from ai_coding_harness.server.run_store import (
    RunBuffer,
    RunCursorExpired,
    RunInProgress,
    RunLock,
    has_running_output,
    request_output_cancel,
    run_buffer_key,
)


class GatewayRunHub:
    """Gateway coordinator: no local Agent task is started here."""

    def __init__(
        self, *, queue: RedisRunQueue, buffer: RunBuffer, lock: RunLock,
        database: Database | None = None,
    ) -> None:
        self._buffer = buffer
        self.execution_lock = lock
        self._queue = queue
        self._database = database

    async def publish_job(self, job: AgentJob) -> str:
        session_id = job.session_id
        if job.execution_id is None:
            raise ValueError("Distributed jobs require an execution ID")
        if not await self._queue.publish(job):
            raise RunInProgress(session_id)
        return job.execution_id

    async def is_running(self, session_id: str) -> bool:
        if await self._active_execution(session_id) is not None:
            return True
        return await self.has_pending_work(session_id)

    async def has_pending_work(self, session_id: str) -> bool:
        """Check Redis queue and output before opening a session transaction."""
        if await self._queue.has_job(session_id):
            return True
        return await has_running_output(self._buffer, self.execution_lock, session_id)

    async def is_busy_for_archive(self, session_id: str) -> bool:
        if await self.is_running(session_id):
            return True
        # The worker can still hold the lease before any output is visible.
        return not self.execution_lock.cross_process or await self.execution_lock.held(session_id)

    async def _active_execution(self, session_id: str) -> str | None:
        if self._database is None:
            return None
        async with self._database.session() as db:
            return await db.scalar(
                select(ExecutionRun.id).join(AgentSession, AgentSession.id == ExecutionRun.session_id)
                .where(AgentSession.public_id == session_id, ExecutionRun.status.in_(ACTIVE))
                .order_by(ExecutionRun.created_at.desc(), ExecutionRun.id.desc()).limit(1)
            )

    async def latest_run_id(self, session_id: str) -> str | None:
        return await self._active_execution(session_id) or await self._buffer.latest_run_id(session_id)

    async def has_run(self, session_id: str, run_id: str) -> bool:
        return await self._buffer.exists(run_buffer_key(session_id, run_id))

    async def snapshot(self, session_id: str, execution_id: str) -> dict[str, Any] | None:
        return await self._buffer.snapshot(run_buffer_key(session_id, execution_id))

    async def cancel(self, session_id: str) -> bool:
        if execution_id := await self._active_execution(session_id):
            await self._buffer.request_cancel(run_buffer_key(session_id, execution_id))
            return True
        if not self.execution_lock.cross_process:
            return False
        return await request_output_cancel(self._buffer, session_id, await self.latest_run_id(session_id))

    async def subscribe(
        self, session_id: str, after: int = 0, *, run_id: str | None = None,
    ) -> AsyncIterator[tuple[int, dict[str, Any]]]:
        selected = run_id or await self.latest_run_id(session_id)
        if selected is None:
            return
        key = run_buffer_key(session_id, selected)
        while True:
            frames = await self._buffer.read_wait(key, after)
            for seq, frame in frames:
                after = seq
                yield seq, frame
                if frame.get("type") == "done":
                    return
            if not frames:
                if await self._buffer.exists(key) and await self._buffer.is_done(key):
                    return
                if self._database is not None:
                    async with self._database.session() as db:
                        status = await db.scalar(
                            select(ExecutionRun.status).join(AgentSession, AgentSession.id == ExecutionRun.session_id)
                            .where(ExecutionRun.id == selected, AgentSession.public_id == session_id)
                        )
                    if status not in ACTIVE:
                        raise RunCursorExpired(key)
