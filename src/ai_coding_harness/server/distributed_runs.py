"""ASGI-side RunHub that submits work to separate Agent workers."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ai_coding_harness.server.run_queue import AgentJob, ChatJob, RedisRunQueue, ResumeJob
from ai_coding_harness.server.run_store import run_buffer_key
from ai_coding_harness.server.runs import RunHub, RunInProgress


class DistributedRunHub(RunHub):
    """Gateway coordinator: no local Agent task is started here."""

    def __init__(self, service, *, queue: RedisRunQueue, **kwargs: Any) -> None:
        super().__init__(service, **kwargs)
        self._queue = queue

    async def _dispatch(self, session, job: AgentJob) -> str:
        session_id = job.session_id
        if isinstance(job, ResumeJob) and job.execution_id:
            # The database has already assigned this execution. Never rotate its
            # stream on an ambiguous Redis failure or overwrite another live one.
            if not await self.has_run(session_id, job.execution_id):
                if await self.is_running(session_id):
                    raise RunInProgress(session_id)
                await self._buffer.open(session_id, execution_id=job.execution_id)
            if not await self._queue.publish_resume(job):
                raise RunInProgress(session_id)
            return job.execution_id
        if await self._queue.has_job(session_id):
            raise RunInProgress(session_id)
        if await self._buffer.exists(session_id) and not await self._buffer.is_done(
            session_id
        ):
            raise RunInProgress(session_id)
        if not await self._queue.reserve(session_id):
            raise RunInProgress(session_id)
        execution_id = None
        try:
            if isinstance(job, ChatJob) and await self.pending_interrupt(session):
                raise RunInProgress(session_id)
            execution_id = await self._buffer.open(session_id)
            await self._queue.publish_reserved(replace(job, execution_id=execution_id))
        except BaseException:
            try:
                if execution_id:
                    await self._buffer.finish(run_buffer_key(session_id, execution_id))
            finally:
                await self._queue.release_marker(session_id)
            raise
        return execution_id

    async def is_running(self, session_id: str) -> bool:
        if await self._queue.has_job(session_id):
            return True
        return await super().is_running(session_id)


__all__ = ["DistributedRunHub"]
