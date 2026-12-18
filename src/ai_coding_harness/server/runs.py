"""Own background Agent runs independently of HTTP and serve per-execution replay.

Workers share Redis Streams and use a watcher for cross-process cancellation
and lock renewal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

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
    RunLock,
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


class RunInProgress(RuntimeError):
    """同一会话已有一轮在跑 —— 两轮并发会互相踩（同一个 thread_id、同一个工作区）。"""

@dataclass
class _Local:
    """Local handle for one execution and its output stream."""

    execution_id: str
    task: asyncio.Task | None = None
    started: bool = False
    cancel_requested: bool = False
    done: bool = False
    watcher: asyncio.Task | None = None
    session: Any = None


class RunAccess:
    """Subscribe to published frames and coordinate cancellation / interrupts.

    The gateway and local executor share this contract, not an execution task registry.
    """

    def __init__(
        self, service: HarnessService, *, buffer: RunBuffer, lock: RunLock,
    ) -> None:
        self._service = service
        self._buffer = buffer
        self._lock = lock

    async def start(self, session_id: str, session: Session, message: str, **kwargs: Any) -> str:
        raise NotImplementedError

    async def start_resume(
        self, session: Session, *, interrupt_id: str, decision: str, logical_run_id: str | None,
        execution_id: str | None = None,
    ) -> str:
        """Schedule a continuation and return its SSE execution ID."""
        return await self._dispatch(
            session, ResumeJob(
                session_id=str(session.public_id), run_id=logical_run_id or uuid4().hex, execution_id=execution_id,
                interrupt_id=interrupt_id, decision=decision, actor_id=getattr(session, "request_actor_id", None),
            ),
        )

    async def _dispatch(self, session: Session, job: AgentJob) -> str:
        raise NotImplementedError

    async def latest_run_id(self, session_id: str) -> str | None:
        return await self._buffer.latest_run_id(session_id)

    async def has_run(self, session_id: str, run_id: str) -> bool:
        return await self._buffer.exists(run_buffer_key(session_id, run_id))

    async def has_execution_lease(self, session_id: str) -> bool:
        return await self._lock.held(session_id)

    async def is_run_finished(self, session_id: str, run_id: str) -> bool:
        return await self._buffer.is_done(run_buffer_key(session_id, run_id))

    async def subscribe(
        self, session_id: str, after: int = 0, *, run_id: str | None = None
    ) -> AsyncIterator[tuple[int, dict[str, Any]]]:
        """从帧号 ``after`` 之后开始产帧，直到本轮结束。

        会话没有在跑（也从没跑过）就直接返回，调用方得到一条空流。订阅者随时可以弃流
        （``aclose()`` / 被取消），**不会**影响运行本身。
        """
        selected = run_id or await self._buffer.latest_run_id(session_id)
        if selected is None:
            return
        key = run_buffer_key(session_id, selected)
        cursor = max(after, 0)
        while True:
            finished = await self._buffer.is_done(key)
            frames = await (
                self._buffer.read(key, cursor) if finished
                else self._buffer.read_wait(key, cursor)
            )
            for seq, frame in frames:
                cursor = seq
                yield seq, frame
                if frame.get("type") == "done":
                    return
            if finished and not frames:
                return


    # -- 状态与清理 ---------------------------------------------------------
    async def pending_clarification(self, session: Session) -> dict[str, Any] | None:
        """当前会话的待澄清项（刷新页面时前端恢复弹窗用）。"""
        return await self._service.pending_clarification(session)

    async def fail_resume_execution(self, job: AgentJob) -> None:
        if isinstance(job, ResumeJob) and job.execution_id:
            await self._service.fail_resume_execution(job.session_id, job.interrupt_id, job.execution_id)

    async def pending_interrupt(self, session: Session) -> dict[str, Any] | None:
        lookup = getattr(self._service, "pending_interrupt", None)
        return await lookup(session) if lookup is not None else None

    async def is_running(self, session_id: str) -> bool:
        """这个会话现在有没有一轮在跑（本进程的、或别的 worker 的）。"""
        if not await self._buffer.exists(session_id):
            return False
        if await self._buffer.is_done(session_id):
            return False
        # 部署在不同进程时，Redis 输出可能仍在保留期内，但没有租约就不再算正在运行。
        if not await self._lock.held(session_id):
            logger.warning("本轮已无持有者（进程重启或被杀），按未在跑处理：%s", session_id)
            return False
        return True

    async def is_busy_for_archive(self, session_id: str) -> bool:
        if await self.is_running(session_id):
            return True
        # In distributed mode, an unavailable Redis lock must fail closed. A worker
        # can still own the workspace even when the gateway cannot see its buffer.
        return not self._lock.cross_process or await self._lock.held(session_id)

    async def cancel(self, session_id: str) -> bool:
        """Stop execution without discarding already published frames."""
        if not self._lock.cross_process:
            return False

        selected = await self.latest_run_id(session_id)
        if selected is None:
            return False
        key = run_buffer_key(session_id, selected)
        if await self._buffer.is_done(key):
            return False
        await self._buffer.request_cancel(key)
        return True


    async def shutdown(self) -> None:
        pass


class RunHub(RunAccess):
    """运行注册表：启动、订阅、取状态、取消。

    由 Worker 注入 Redis 缓冲和运行锁。
    ``poll_interval`` 只用于 distributed 的 watcher（检查终止请求及
    运行权续期），与订阅等待无关。
    """

    def __init__(
        self,
        service: HarnessService,
        *,
        buffer: RunBuffer,
        lock: RunLock,
        poll_interval: float = 0.2,
        renew_interval: float = 30.0,
        text_batch_chars: int = 1,
        text_batch_flush_seconds: float = 0.0,
    ) -> None:
        super().__init__(
            service,
            buffer=buffer,
            lock=lock,
        )
        self._poll = poll_interval
        self._renew_interval = renew_interval
        self._text_batch_chars = max(1, int(text_batch_chars))
        self._text_batch_flush_seconds = max(0.0, float(text_batch_flush_seconds))
        self._runs: dict[str, _Local] = {}

    async def start(
        self,
        session_id: str,
        session: Session,
        message: str,
        *,
        logical_run_id: str | None = None,
        clarification_id: str | None = None,
        choice: int | str | None = None,
        answers: list[dict[str, Any]] | None = None,
    ) -> str:
        return await self._dispatch(
            session, ChatJob(
                session_id=session_id, run_id=logical_run_id or uuid4().hex, execution_id=None, message=message,
                clarification_id=clarification_id, choice=choice, answers=answers,
                actor_id=getattr(session, "request_actor_id", None),
            ),
        )

    async def _dispatch(self, session: Session, job: AgentJob) -> str:
        return await self._start_job(session, job, open_buffer=True)

    async def execute_job(
        self, session: Session, job: AgentJob, *, finalize: FinalizeExecution | None = None,
    ) -> str:
        """Start a claimed job. The first output frame creates the Redis stream."""
        return await self._start_job(session, job, open_buffer=False, finalize=finalize)

    async def _start_job(
        self, session: Session, job: AgentJob, *, open_buffer: bool, finalize: FinalizeExecution | None = None,
    ) -> str:
        session_id = job.session_id
        current = self._runs.get(session_id)
        if current is not None and not current.done:
            raise RunInProgress(session_id)
        if not await self._lock.acquire(session_id):
            raise RunInProgress(session_id)
        try:
            if isinstance(job, ChatJob) and await self.pending_interrupt(session):
                raise RunInProgress(session_id)
            execution_id = job.execution_id
            if open_buffer:
                execution_id = execution_id or uuid4().hex
                if initializer := getattr(self._buffer, "open", None):
                    await initializer(session_id, execution_id=execution_id)
            elif execution_id is None:
                execution_id = await self.latest_run_id(session_id)
            if execution_id is None:
                raise RunCursorExpired(session_id)
        except BaseException:
            await self._lock.release(session_id)
            raise
        job = replace(job, execution_id=execution_id, run_id=job.run_id or execution_id)
        run = _Local(execution_id=execution_id, session=session)
        self._runs[session_id] = run
        run.task = asyncio.create_task(self._pump(session, job, run, finalize), name=f"run:{session_id}")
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
                        ("choice", job.choice),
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
            current_logical_run.reset(run_token)
            current_execution_id.reset(execution_token)
            current_execution_outcome.reset(outcome_token)
            try:
                await output.finish()
                if finalize:
                    await finalize(outcome.status, outcome.detail)
                    await self._close_output(output_key, final_frame)
                else:
                    await self._buffer.finish(output_key)
            finally:
                try:
                    await self._lock.release(session_id)
                finally:
                    run.done = True

    async def _close_output(self, key: str, frame: dict[str, Any]) -> None:
        try:
            await self._buffer.append(key, frame)
            await self._buffer.finish(key)
        except Exception:
            logger.warning("输出流结束事件发送失败 execution=%s", key, exc_info=True)

    async def _watch(self, session_id: str, run: _Local) -> None:
        """盯两件事：别处发来的终止请求（跨 worker），以及运行权的续期。

        本进程的取消不走这条路（``cancel`` 直接 cancel task，用户不用等一个轮询周期）；
        这里兜的是「用户在 A 上点了终止，而这一轮挂在 B 上」。轮次结束时自己退出。
        """
        loop = asyncio.get_running_loop()
        next_renew = loop.time() + self._renew_interval
        while True:
            await asyncio.sleep(self._poll)
            if run.task is None or run.task.done():
                return
            try:
                if await self._buffer.cancel_requested(run_buffer_key(session_id, run.execution_id)):
                    logger.info("收到别处的终止请求，取消本轮：public_id=%s", session_id)
                    self._request_local_cancel(run)
                    return
                if loop.time() >= next_renew:
                    next_renew = loop.time() + self._renew_interval
                    if not await self._lock.renew(session_id):
                        # 续期失败有两种，处理完全不同：
                        # ① **钥匙只是过期了**（Redis 抖动时续期失败最常见：隧道抖一下 →
                        #    TTL 到点 → 钥匙没了 → 之后每次 renew 都失败）。实测 2026-10-12：
                        #    一轮从 20:43 起就这样「无主」跑了 95 分钟，UI 的订阅还先收尾了。
                        # ② 真被别的 worker 抢走。先试着**重新拿回**：自己的钥匙过期时这一下
                        #    就拿回来了；拿不回来说明确实有别人在跑。
                        if await self._lock.acquire(session_id):
                            logger.info(
                                "运行权已过期，本进程重新取回（Redis 抖动后常见）：%s",
                                session_id,
                            )
                        else:
                            logger.warning(
                                "会话运行权已被别的 worker 持有，本轮收尾（不无主地继续写同一个"
                                "会话）：%s",
                                session_id,
                            )
                            self._request_local_cancel(run)
                            return
            except Exception:  # pragma: no cover —— 两个实现都自己吞了，兜个底
                logger.exception("检查运行状态时出错：public_id=%s", session_id)

    # -- 订阅 ---------------------------------------------------------------
    async def is_running(self, session_id: str) -> bool:
        local = self._runs.get(session_id)
        if local is not None and not local.done:
            return True
        return await super().is_running(session_id)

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

    async def fail_external_run(
        self, session_id: str, error: str, *, run_id: str | None = None
    ) -> None:
        """Terminate a gateway-created run that failed before a local task started."""
        selected = run_id or await self.latest_run_id(session_id)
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
        return await super().cancel(session_id)

    async def shutdown(self) -> None:
        """进程退出前收掉所有在跑的轮次，别让它们在后端已经拆池子时还去写库。"""
        await super().shutdown()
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
