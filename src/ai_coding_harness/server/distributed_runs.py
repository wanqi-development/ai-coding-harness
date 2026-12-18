"""ASGI-side RunHub that submits work to separate Agent workers."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import select

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import ACTIVE
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server.run_queue import AgentJob, ChatJob, RedisRunQueue
from ai_coding_harness.server.run_store import RunBuffer, RunCursorExpired, RunLock, run_buffer_key
from ai_coding_harness.server.runs import RunAccess, RunInProgress

if TYPE_CHECKING:
    from ai_coding_harness.server.service import HarnessService
    from ai_coding_harness.session.context import Session


class DistributedRunHub(RunAccess):
    """Gateway coordinator: no local Agent task is started here."""

    def __init__(
        self, service: HarnessService, *, queue: RedisRunQueue, buffer: RunBuffer, lock: RunLock,
        database: Database | None = None,
    ) -> None:
        super().__init__(service, buffer=buffer, lock=lock)
        self._queue = queue
        self._database = database

    async def _dispatch(self, session: Session, job: AgentJob) -> str:
        if isinstance(job, ChatJob) and await self.pending_interrupt(session):
            raise RunInProgress(job.session_id)
        return await self.publish_job(replace(job, execution_id=job.execution_id or uuid4().hex))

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
        if await self._queue.has_job(session_id):
            return True
        return await super().is_running(session_id)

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
        return await self._active_execution(session_id) or await super().latest_run_id(session_id)

    async def cancel(self, session_id: str) -> bool:
        if execution_id := await self._active_execution(session_id):
            await self._buffer.request_cancel(run_buffer_key(session_id, execution_id))
            return True
        return await super().cancel(session_id)

    async def subscribe(self, session_id: str, after: int = 0, *, run_id: str | None = None):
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


__all__ = ["DistributedRunHub"]
