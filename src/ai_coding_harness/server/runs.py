"""Own background Agent runs independently of HTTP and serve per-run replay.

Workers share Redis Streams and use a watcher for cross-process cancellation
and lock renewal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ai_coding_harness.server.output_run_context import current_output_run
from ai_coding_harness.server.run_frame_writer import QueuedRunOutput, RunFrameWriter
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

# 兜底错误的固定措辞：运行在 ``service.chat`` 接得住的地方炸了，原始异常文本可能夹带
# 工具输出，不进帧、只进日志。
RUN_ERROR_MESSAGE = "本轮运行异常，请重试。"


class RunInProgress(RuntimeError):
    """同一会话已有一轮在跑 —— 两轮并发会互相踩（同一个 thread_id、同一个工作区）。"""

@dataclass
class _Local:
    """本进程这一轮的句柄；帧由 RunBuffer 按 run_id 保存。"""

    run_id: str
    task: asyncio.Task | None = None
    started: bool = False
    cancel_requested: bool = False
    done: bool = False
    watcher: asyncio.Task | None = None
    session: Any = None


class RunAccess:
    """Subscribe to published frames and coordinate cancellation / Git approval.

    The gateway and local executor share this contract, not an execution task registry.
    """

    def __init__(
        self, service: HarnessService, *, buffer: RunBuffer, lock: RunLock,
        approval_expiry_dispatch=None,
    ) -> None:
        self._service = service
        self._buffer = buffer
        self._lock = lock
        self._approval_timers: dict[str, asyncio.Task] = {}
        self._approval_expiry_dispatch = approval_expiry_dispatch or self.resolve_git_approval

    async def start(self, session_id: str, session: Session, message: str, **kwargs: Any) -> str:
        raise NotImplementedError

    async def latest_run_id(self, session_id: str) -> str | None:
        return await self._buffer.latest_run_id(session_id)

    async def has_run(self, session_id: str, run_id: str) -> bool:
        return await self._buffer.exists(run_buffer_key(session_id, run_id))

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

    async def _pending_approval(self, session: Session) -> dict[str, Any] | None:
        lookup = getattr(self._service, "pending_git_approval", None)
        return await lookup(session) if lookup is not None else None

    async def pending_git_approval(self, session: Session) -> dict[str, Any] | None:
        pending = await self._pending_approval(session)
        if pending is not None:
            self._schedule_approval_expiry(session, pending)
        return pending

    def _schedule_approval_expiry(self, session: Session, pending: dict[str, Any]) -> None:
        approval_id = pending["approval_id"]
        credential = pending.get("kind") == "command_environment"
        if approval_id in self._approval_timers or (credential and pending.get("run_id")):
            return

        async def expire() -> None:
            try:
                deadline = datetime.fromisoformat(pending["expires_at"])
                await asyncio.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()))
                attempts = 0
                while True:
                    try:
                        await self._approval_expiry_dispatch(
                            session, approval_id=approval_id, choice="deny"
                        )
                        return
                    except (RunInProgress, RedisConnectionError, RedisTimeoutError) as exc:
                        attempts += 1
                        if not credential:
                            if not isinstance(exc, RunInProgress):
                                raise
                            if attempts >= 5:
                                return
                        await asyncio.sleep(min(attempts, 30) if credential else 1)
            except Exception:
                logger.exception("Git approval expiry failed: %s", approval_id)
            finally:
                if self._approval_timers.get(approval_id) is asyncio.current_task():
                    self._approval_timers.pop(approval_id, None)

        self._approval_timers[approval_id] = asyncio.create_task(expire())

    async def resolve_git_approval(
        self,
        session: Session,
        *,
        approval_id: str,
        choice: str,
    ) -> dict[str, Any] | None:
        data = await self._pending_approval(session)
        if data is None or data["approval_id"] != approval_id:
            return None
        from ai_coding_harness.db.dao.git_approvals import approval_choice_valid

        if not approval_choice_valid(data.get("action", ""), choice, data["options"]):
            raise ValueError("无效审批选项")
        run_id = await self.start(
            session.public_id, session, "", approval=(approval_id, choice)
        )
        timer = self._approval_timers.pop(approval_id, None)
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        return {**data, "run_id": run_id}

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
        timers = tuple(self._approval_timers.values())
        for timer in timers:
            timer.cancel()
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
        self._approval_timers.clear()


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
        approval_expiry_dispatch=None,
    ) -> None:
        super().__init__(
            service,
            buffer=buffer,
            lock=lock,
            approval_expiry_dispatch=approval_expiry_dispatch,
        )
        self._poll = poll_interval
        self._renew_interval = renew_interval
        self._text_batch_chars = max(1, int(text_batch_chars))
        self._text_batch_flush_seconds = max(0.0, float(text_batch_flush_seconds))
        self._runs: dict[str, _Local] = {}

    # -- 启动 ---------------------------------------------------------------
    async def start(
        self,
        session_id: str,
        session: Session,
        message: str,
        *,
        clarification_id: str | None = None,
        choice: int | str | None = None,
        answers: list[dict[str, Any]] | None = None,
        open_buffer: bool = True,
        run_id: str | None = None,
        approval: tuple[str, str] | None = None,
    ) -> str:
        """起一轮；同一会话已有在跑的轮次时抛 ``RunInProgress``。

        两道判定：**本地注册表**（这一轮就在这个进程里，含 task 是否已经结束）与
        **运行权**（本地锁保护启动窗口；Redis 锁也保护跨进程运行）。
        新轮次只更新最新轮次索引，不覆盖仍可重放的旧轮次。
        """
        current = self._runs.get(session_id)
        if current is not None and not current.done:
            raise RunInProgress(session_id)
        if not await self._lock.acquire(session_id):
            raise RunInProgress(session_id)
        try:
            if approval is None and await self.pending_git_approval(session):
                raise RunInProgress(session_id)
            if open_buffer:
                run_id = await self._buffer.open(session_id)
            elif run_id is None:
                run_id = await self.latest_run_id(session_id)
            if run_id is None:
                raise RunCursorExpired(session_id)
            if not open_buffer and await self.is_run_finished(session_id, run_id):
                await self._lock.release(session_id)
                return run_id
        except BaseException:
            await self._lock.release(session_id)
            raise
        run = _Local(run_id=run_id, session=session)
        self._runs[session_id] = run
        run.task = asyncio.create_task(
            self._pump(
                session_id,
                session,
                message,
                run,
                clarification_id=clarification_id,
                choice=choice,
                answers=answers,
                approval=approval,
            ),
            name=f"run:{session_id}",
        )
        if self._lock.cross_process:
            # 只有跨进程那份才需要盯：本进程的取消是直接 cancel，没有可盯的东西
            run.watcher = asyncio.create_task(
                self._watch(session_id, run), name=f"watch:{session_id}"
            )
        return run_id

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
        self,
        session_id: str,
        session: Session,
        message: str,
        run: _Local,
        *,
        clarification_id: str | None = None,
        choice: int | str | None = None,
        answers: list[dict[str, Any]] | None = None,
        approval: tuple[str, str] | None = None,
    ) -> None:
        """把 ``service.chat()`` 的帧搬进缓冲，直到它结束。

        ``session_id`` 用 ``start`` 传进来的那一个（缓冲的键就是它），**不要**改从
        ``session.public_id`` 现取 —— 两个来源在测试里就不相等，帧会写到没人读的键上
        （现象是订阅者永远等下去）。
        """
        output_key = run_buffer_key(session_id, run.run_id)
        writer = RunFrameWriter(
            self._buffer, output_key,
            max_chars=self._text_batch_chars,
            flush_seconds=self._text_batch_flush_seconds,
        )

        output = QueuedRunOutput(writer)
        token = current_output_run.set(run.run_id)
        run.started = True
        pending = None
        try:
            if run.cancel_requested:
                raise asyncio.CancelledError
            extra = {
                key: value
                for key, value in (
                    ("clarification_id", clarification_id),
                    ("choice", choice),
                    ("answers", answers),
                )
                if value is not None
            }
            frames = (
                self._service.resume_git_approval(session, *approval)
                if approval is not None
                else self._service.chat(session, message, **extra)
            )
            async with aclosing(frames):
                async for frame in frames:
                    if frame.get("type") == "approval":
                        pending = frame["approval"]
                    output.offer(frame)
        except asyncio.CancelledError:
            await output.abort()
            try:
                await self._buffer.append(output_key, {"type": "done", "cancelled": True})
            except Exception:
                logger.warning("发送取消标识失败：run_id=%s", run.run_id, exc_info=True)
            raise
        except Exception:
            logger.exception("本轮运行异常：public_id=%s", session_id)
            output.offer({"type": "error", "error": RUN_ERROR_MESSAGE})
        finally:
            current_output_run.reset(token)
            await output.finish()
            # 收尾不能再抛：这里已经是无主的异步任务，抛出去只会变成一条
            # 「Task exception was never retrieved」的噪音（缓冲/锁自己会降级，不会上抛）
            try:
                await self._buffer.finish(output_key)
            except Exception:  # pragma: no cover —— 两个实现都自己吞了，兜个底
                logger.exception("收尾运行时状态时出错：public_id=%s", session_id)
            finally:
                await self._lock.release(session_id)
            run.done = True
            if pending is not None:
                self._schedule_approval_expiry(session, pending)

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
                if await self._buffer.cancel_requested(run_buffer_key(session_id, run.run_id)):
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

    async def is_output_interrupted(self, session: Session, run_id: str) -> bool:
        check = getattr(self._service, "is_output_interrupted", None)
        if check is None or not await check(session, run_id):
            return False
        try:
            await self._buffer.finish(run_buffer_key(str(session.public_id), run_id))
        except Exception:
            logger.warning("无法收尾已中断的输出流：run_id=%s", run_id, exc_info=True)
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
        if await self._buffer.is_done(key):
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
