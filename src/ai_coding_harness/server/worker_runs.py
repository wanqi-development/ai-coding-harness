"""Execute Agent jobs and manage Worker-local tasks.

Workers share Redis Streams and use a watcher for cross-process cancellation
and a separate watchdog for lock renewal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from redis.exceptions import RedisError

from ai_coding_harness.db.dao.execution_runs import ExecutionStatus
from ai_coding_harness.server.output_run_context import (
    ExecutionOutcome,
    current_execution_id,
    current_execution_outcome,
    current_logical_run,
)
from ai_coding_harness.server.run_frame_writer import QueuedRunOutput, RunFrameWriter
from ai_coding_harness.server.run_queue import AgentJob, ChatJob, ResumeJob
from ai_coding_harness.server.run_store import (
    RunBuffer,
    RunCursorExpired,
    RunInProgress,
    RunLease,
    RunLock,
    has_running_output,
    request_output_cancel,
    run_buffer_key,
)

if TYPE_CHECKING:
    from ai_coding_harness.server.service import HarnessService
    from ai_coding_harness.session.manager import Session

logger = logging.getLogger(__name__)
FinalizeExecution = Callable[[ExecutionStatus, dict[str, Any] | None], Awaitable[None]]

# 兜底错误的固定措辞：运行在 ``service.chat`` 接得住的地方炸了，原始异常文本可能夹带
# 工具输出，不进帧、只进日志。
RUN_ERROR_MESSAGE = "本轮运行异常，请重试。"


@dataclass
class _Local:
    """Local handle for one execution and its output stream."""

    execution_id: str
    task: asyncio.Task | None = None
    started: bool = False
    finishing: bool = False
    lease_lost: bool = False
    cancel_requested: bool = False
    done: bool = False
    watcher: asyncio.Task | None = None
    session: Any = None


class WorkerRunHub:
    """Worker 运行注册表：执行、监控、写入输出和清理。

    由 Worker 注入 Redis 缓冲和运行锁。
    poll_interval 仅控制跨进程取消请求的轮询间隔。
    """

    def __init__(
        self,
        service: HarnessService,
        *,
        buffer: RunBuffer,
        lock: RunLock,
        poll_interval: float = 0.2,
        text_batch_chars: int = 1,
        text_batch_flush_seconds: float = 0.0,
    ) -> None:
        self._service = service
        self._buffer = buffer
        self._lock = lock
        self._poll = poll_interval
        self._text_batch_chars = max(1, int(text_batch_chars))
        self._text_batch_flush_seconds = max(0.0, float(text_batch_flush_seconds))
        self._runs: dict[str, _Local] = {}

    async def execute_job(
        self, session: Session, job: AgentJob, *, finalize: FinalizeExecution | None = None,
    ) -> str:
        """Start a claimed job. The first output frame creates the Redis stream."""
        session_id = job.session_id
        current = self._runs.get(session_id)
        if current is not None and not current.done:
            raise RunInProgress(session_id)
        run = _Local(execution_id=job.execution_id or "", session=session)

        def on_lost() -> None:
            run.lease_lost = True
            if not run.finishing:
                self._request_local_cancel(run)

        lease = await self._lock.acquire(session_id, on_lost=on_lost)
        if lease is None:
            raise RunInProgress(session_id)
        try:
            if isinstance(job, ChatJob) and await self._has_pending_interrupt(session):
                raise RunInProgress(session_id)
            execution_id = job.execution_id
            if execution_id is None:
                execution_id = await self._buffer.latest_run_id(session_id)
            if execution_id is None:
                raise RunCursorExpired(session_id)
            if run.lease_lost:
                raise RunInProgress(session_id)
        except BaseException:
            await lease.release()
            raise
        job = replace(job, execution_id=execution_id, run_id=job.run_id or execution_id)
        run.execution_id = execution_id
        self._runs[session_id] = run
        run.task = asyncio.create_task(self._pump(session, job, run, finalize, lease), name=f"run:{session_id}")
        if self._lock.cross_process:
            run.watcher = asyncio.create_task(
                self._watch(session_id, run), name=f"watch:{session_id}"
            )
        return execution_id

    @staticmethod
    def _request_local_cancel(run: _Local) -> bool:
        if run.done or run.cancel_requested or run.task is None or run.task.done():
            return False
        run.cancel_requested = True
        # Cancelling before the task first steps would skip its try/finally.
        # In that case let the pump observe the flag and run its normal cleanup.
        if run.started:
            run.task.cancel()
        return True


    async def _pump(
        self, session: Session, job: AgentJob, run: _Local, finalize: FinalizeExecution | None,
        lease: RunLease,
    ) -> None:
        session_id = job.session_id
        output_key = run_buffer_key(session_id, run.execution_id)
        writer = RunFrameWriter(
            self._buffer, output_key,
            max_chars=self._text_batch_chars,
            flush_seconds=self._text_batch_flush_seconds,
        )

        output = QueuedRunOutput(writer)
        execution_token = current_execution_id.set(run.execution_id)
        run_token = current_logical_run.set(job.run_id)
        outcome = ExecutionOutcome()
        outcome_token = current_execution_outcome.set(outcome if finalize else None)
        final_frame = {"type": "done"}
        run.started = True
        try:
            if finalize:
                with suppress(RedisError):
                    run.cancel_requested |= await self._buffer.cancel_requested(output_key)
            if run.cancel_requested:
                raise asyncio.CancelledError
            if isinstance(job, ResumeJob):
                frames = self._service.resume_interrupt(session, job.interrupt_id, job.decision)
            else:
                extra = {
                    key: value
                    for key, value in (
                        ("clarification_id", job.clarification_id),
                        ("legacy_choice", job.legacy_choice),
                        ("answers", job.answers),
                    )
                    if value is not None
                }
                frames = self._service.chat(session, job.message, **extra)
            async with aclosing(frames):
                async for frame in frames:
                    if finalize and frame["type"] == "done":
                        final_frame = frame
                        if frame.get("paused") and outcome.status == ExecutionStatus.COMPLETED:
                            outcome.status = ExecutionStatus.PAUSED
                    else:
                        if frame["type"] == "error":
                            outcome.status = ExecutionStatus.FAILED
                        output.offer(frame)
        except asyncio.CancelledError:
            await output.abort()
            outcome.status = ExecutionStatus.CANCELLED
            final_frame = {"type": "done", "cancelled": True}
            if finalize is None:
                await self._close_output(output_key, final_frame)
                raise
        except Exception:
            logger.exception("本轮运行异常：public_id=%s", session_id)
            outcome.status = ExecutionStatus.FAILED
            output.offer({"type": "error", "error": RUN_ERROR_MESSAGE})
        finally:
            run.finishing = True
            current_logical_run.reset(run_token)
            current_execution_id.reset(execution_token)
            current_execution_outcome.reset(outcome_token)
            try:
                await output.finish()
                if finalize:
                    if run.lease_lost:
                        outcome.status = ExecutionStatus.INTERRUPTED
                    await finalize(outcome.status, outcome.detail)
                    await self._close_output(output_key, final_frame)
                else:
                    await self._buffer.finish(output_key)
            finally:
                try:
                    await lease.release()
                finally:
                    run.done = True

    async def _close_output(self, key: str, frame: dict[str, Any]) -> None:
        try:
            await self._buffer.append(key, frame)
            await self._buffer.finish(key)
        except Exception:
            logger.warning("输出流结束事件发送失败 execution=%s", key, exc_info=True)

    async def _watch(self, session_id: str, run: _Local) -> None:
        """轮询其他进程发出的取消请求。"""
        while True:
            await asyncio.sleep(self._poll)
            if run.task is None or run.task.done():
                return
            try:
                if await self._buffer.cancel_requested(run_buffer_key(session_id, run.execution_id)):
                    logger.info("收到别处的终止请求，取消本轮：public_id=%s", session_id)
                    self._request_local_cancel(run)
                    return
            except Exception:
                logger.exception("检查取消请求时出错：session_id=%s", session_id)

    async def _has_pending_interrupt(self, session: Session) -> bool:
        lookup = getattr(self._service, "pending_interrupt", None)
        return lookup is not None and bool(await lookup(session))

    async def has_execution_lease(self, session_id: str) -> bool:
        return await self._lock.held(session_id)

    async def is_running(self, session_id: str) -> bool:
        local = self._runs.get(session_id)
        if local is not None and not local.done:
            return True
        return await has_running_output(self._buffer, self._lock, session_id)

    async def is_output_interrupted(self, session: Session, execution_id: str) -> bool:
        check = getattr(self._service, "is_output_interrupted", None)
        if check is None or not await check(session, execution_id):
            return False
        try:
            await self._buffer.finish(run_buffer_key(str(session.public_id), execution_id))
        except Exception:
            logger.warning("无法收尾已中断的输出流：execution_id=%s", execution_id, exc_info=True)
        return True

    async def wait(self, session_id: str) -> None:
        """Wait for a locally started worker run to finish."""
        local = self._runs.get(session_id)
        if local is None or local.task is None:
            return
        await asyncio.shield(local.task)

    async def fail_resume_execution(self, job: AgentJob) -> None:
        if isinstance(job, ResumeJob) and job.execution_id:
            await self._service.fail_resume_execution(job.session_id, job.interrupt_id, job.execution_id)

    async def fail_external_run(
        self, session_id: str, error: str, *, run_id: str | None = None
    ) -> None:
        """Terminate a gateway-created run that failed before a local task started."""
        selected = run_id or await self._buffer.latest_run_id(session_id)
        if selected is None:
            return
        key = run_buffer_key(session_id, selected)
        if await self._buffer.exists(key) and await self._buffer.is_done(key):
            return
        await self._buffer.append(key, {"type": "error", "error": error})
        await self._buffer.append(key, {"type": "done"})
        await self._buffer.finish(key)

    async def cancel(self, session_id: str) -> bool:
        local = self._runs.get(session_id)
        if local is not None and not local.done:
            return self._request_local_cancel(local)
        if not self._lock.cross_process:
            return False
        selected = await self._buffer.latest_run_id(session_id)
        return await request_output_cancel(self._buffer, session_id, selected)

    async def shutdown(self) -> None:
        """进程退出前收掉所有在跑的轮次，别让它们在后端已经拆池子时还去写库。"""
        tasks: list[asyncio.Task] = []
        sessions: list[Any] = []
        for run in list(self._runs.values()):
            if run.session is not None:
                sessions.append(run.session)
            if run.watcher is not None and not run.watcher.done():
                run.watcher.cancel()
                tasks.append(run.watcher)
            if run.task is not None and not run.task.done():
                self._request_local_cancel(run)
                tasks.append(run.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._runs.clear()
        capture = getattr(self._service, "capture_restart_recovery", None)
        if capture is not None:
            for session in sessions:
                await capture(session)
