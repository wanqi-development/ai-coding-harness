"""一轮对话的「运行宿主」：把智能体的运行从 HTTP 请求的生命周期里剥出来。

背景：``EventSourceResponse`` 收到 ``http.disconnect`` 时会取消整个 task group，而
``service.chat()`` 原来就直接挂在那个 group 上 —— 于是**浏览器一刷新，这一轮就被杀掉**，
``_run_agent`` 走不到收尾的落库，成果与 token 一起丢。

这里让运行跑在自己的 task 里，产出的帧按序号攒着；HTTP 侧只是**订阅**这份缓冲。请求断了
只是少一个订阅者，运行照跑到落库为止；刷新后带游标重新订阅就能接着看。

帧与运行权放在 ``RunBuffer`` / ``RunLock`` 后面（见 ``server/run_store.py``）：

- **单进程**（没配 Redis）：就是原来那份进程内缓冲，语义一字未改；
- **多 worker**（配了 ``REDIS_URL``）：帧、运行权、终止请求都在 Redis 上 —— 刷新后落到
  哪个 worker 都能接回这一轮，同一个会话也不会被两个 worker 同时跑。

本进程内仍留一份轻量注册表：``task`` 句柄只有本进程有（取消、退出时必须够得着），
外加一个唤醒事件 —— **本进程在跑的那一轮走事件驱动**，不给用户多加一次轮询延迟；
只有「别的 worker 在跑」那种订阅才走轮询。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ai_coding_harness.server.run_store import (
    MemoryRunBuffer,
    MemoryRunLock,
    ReplayRunBuffer,
    RunBuffer,
    RunCursorExpired,
    RunLock,
    run_buffer_key,
)
from ai_coding_harness.server.text_batch import TextFrameBatcher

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
    """本进程这一轮的句柄：task + 唤醒信号（**帧不在这儿**，在 ``RunBuffer`` 里）。"""

    task: asyncio.Task | None = None
    event: asyncio.Event = field(default_factory=asyncio.Event)
    done: bool = False
    watcher: asyncio.Task | None = None
    session: Any = None
    run_id: str | None = None


class RunHub:
    """运行注册表：启动、订阅、取状态、取消。

    ``buffer`` / ``lock`` 默认是进程内那套；配了 Redis 时由装配处换成 Redis 版。
    ``poll_interval`` 是**没有本地唤醒**时的轮询间隔（订阅别的 worker 的轮次、以及
    轮询「别处请求终止」），默认 0.2s —— 远小于一次模型往返，用户感知不到。
    """

    def __init__(
        self,
        service: HarnessService,
        *,
        buffer: RunBuffer | None = None,
        lock: RunLock | None = None,
        poll_interval: float = 0.2,
        renew_interval: float = 30.0,
        wait_for_worker: bool = False,
        text_batch_chars: int = 1,
        text_batch_flush_seconds: float = 0.0,
        approval_expiry_dispatch=None,
    ) -> None:
        self._service = service
        self._buffer: RunBuffer = buffer or MemoryRunBuffer()
        self._lock: RunLock = lock or MemoryRunLock()
        self._poll = poll_interval
        self._renew_interval = renew_interval
        self._wait_for_worker = wait_for_worker
        self._text_batch_chars = max(1, int(text_batch_chars))
        self._text_batch_flush_seconds = max(0.0, float(text_batch_flush_seconds))
        self._runs: dict[str, _Local] = {}
        self._approval_timers: dict[str, asyncio.Task] = {}
        self._approval_expiry_dispatch = approval_expiry_dispatch or self.resolve_git_approval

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
    ) -> str | None:
        """起一轮；同一会话已有在跑的轮次时抛 ``RunInProgress``。

        两道判定：**本地注册表**（这一轮就在这个进程里，含 task 是否已经结束）与
        **运行权**（Redis 版才拦得住别的 worker）。上一轮跑完的缓冲会被这一轮顶掉 ——
        ``buffer.open()`` 即清空，不另设过期清理（Redis 那边靠 TTL）。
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
            if not open_buffer and run_id and await self.is_run_finished(session_id, run_id):
                await self._lock.release(session_id)
                return run_id
        except BaseException:
            await self._lock.release(session_id)
            raise
        run = _Local(run_id=run_id)
        run.session = session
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

    async def latest_run_id(self, session_id: str) -> str | None:
        if isinstance(self._buffer, ReplayRunBuffer):
            return await self._buffer.latest_run_id(session_id)
        return None

    async def has_run(self, session_id: str, run_id: str) -> bool:
        return isinstance(self._buffer, ReplayRunBuffer) and await self._buffer.exists(
            run_buffer_key(session_id, run_id)
        )

    async def is_run_finished(self, session_id: str, run_id: str) -> bool:
        return isinstance(self._buffer, ReplayRunBuffer) and await self._buffer.is_done(
            run_buffer_key(session_id, run_id)
        )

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
        batcher = TextFrameBatcher(
            max_chars=self._text_batch_chars,
            flush_seconds=self._text_batch_flush_seconds,
        )
        batch_lock = asyncio.Lock()
        flush_task: asyncio.Task[None] | None = None
        output_key = run_buffer_key(session_id, run.run_id)

        async def append_frames(frames: list[dict[str, Any]]) -> None:
            for frame in frames:
                await self._buffer.append(output_key, frame)
                run.event.set()

        async def flush_after(delay: float) -> None:
            await asyncio.sleep(delay)
            async with batch_lock:
                await append_frames(batcher.flush())

        def schedule_flush() -> None:
            nonlocal flush_task
            delay = batcher.flush_delay()
            if delay is None:
                if flush_task is not None and not flush_task.done():
                    flush_task.cancel()
                return
            if flush_task is None or flush_task.done():
                flush_task = asyncio.create_task(
                    flush_after(delay),
                    name=f"flush-text:{session_id}",
                )

        pending = None
        try:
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
            async for frame in frames:
                if frame.get("type") == "approval":
                    pending = frame["approval"]
                async with batch_lock:
                    await append_frames(batcher.push(frame))
                    schedule_flush()
            async with batch_lock:
                if flush_task is not None and not flush_task.done():
                    flush_task.cancel()
                await append_frames(batcher.flush())
        except asyncio.CancelledError:
            if run.run_id is not None:
                await self._buffer.append(output_key, {"type": "done", "cancelled": True})
            raise  # 用户终止：不是故障，别吞（收尾在 finally）
        except Exception:
            # service.chat 自己接得住的地方（含 _run_agent）都会发 error 帧；走到这里说明
            # 它在更早处就炸了（意图分类、写用户记录）。原始文本不出口。
            async with batch_lock:
                if flush_task is not None and not flush_task.done():
                    flush_task.cancel()
                await append_frames(batcher.flush())
            logger.exception("本轮运行异常：public_id=%s", session_id)
            await self._buffer.append(
                output_key, {"type": "error", "error": RUN_ERROR_MESSAGE}
            )
        finally:
            if flush_task is not None:
                if not flush_task.done():
                    flush_task.cancel()
                await asyncio.gather(flush_task, return_exceptions=True)
            # 收尾不能再抛：这里已经是无主的异步任务，抛出去只会变成一条
            # 「Task exception was never retrieved」的噪音（缓冲/锁自己会降级，不会上抛）
            try:
                await self._buffer.finish(output_key)
            except Exception:  # pragma: no cover —— 两个实现都自己吞了，兜个底
                logger.exception("收尾运行时状态时出错：public_id=%s", session_id)
            finally:
                await self._lock.release(session_id)
            # 先让缓冲「确实结束了」再唤醒订阅者：反过来的话，醒来的订阅者可能看到
            # 「本地这轮完了、缓冲却说还在跑」，于是切回轮询 —— 白等一个周期。
            run.done = True
            run.event.set()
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
                    run.task.cancel()
                    # 与本地取消对齐：缓冲丢掉（订阅者据此收尾，不留半截回放）
                    if run.run_id is None:
                        await self._buffer.clear(session_id)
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
                            run.task.cancel()
                            if run.run_id is None:
                                await self._buffer.clear(session_id)
                            return
            except Exception:  # pragma: no cover —— 两个实现都自己吞了，兜个底
                logger.exception("检查运行状态时出错：public_id=%s", session_id)

    # -- 订阅 ---------------------------------------------------------------
    async def subscribe(
        self, session_id: str, after: int = 0, *, run_id: str | None = None
    ) -> AsyncIterator[tuple[int, dict[str, Any]]]:
        """从帧号 ``after`` 之后开始产帧，直到本轮结束。

        会话没有在跑（也从没跑过）就直接返回，调用方得到一条空流。订阅者随时可以弃流
        （``aclose()`` / 被取消），**不会**影响运行本身。
        """
        if isinstance(self._buffer, ReplayRunBuffer):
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
        if run_id is not None:
            raise RunCursorExpired(run_id)
        if not await self._buffer.exists(session_id):
            return
        cursor = max(after, 0)
        local = self._runs.get(session_id)
        while True:
            for seq, frame in await self._buffer.read(session_id, cursor):
                cursor = seq
                yield seq, frame
            if await self._buffer.is_done(session_id):
                return
            if local is not None and not local.done:
                # 本进程的轮次：**本地的 task 就是权威**，不再拿运行权判一次 —— 锁在 Redis
                # 抖动时可能短暂消失（2026-10-12 实测：钥匙过期后 renew 永远失败，正在跑的
                # 这一轮被自己的订阅者判成「已结束」，界面显示成跑完了）。`_watch` 那边会把
                # 它取回来；真被别人拿走时那一轮会被收尾，届时本地 `done` 就为真了。
                #
                # 清事件 → 再查一次 → 等事件。
                # 「查」在「清」之后、「等」在「查」之后：读完之后才追加的帧必然 set 过
                # 事件，于是不会漏唤醒（原来那句「clear 与查之间没有 await」多了一份存储
                # 之后不再成立，换成了这个顺序）。
                local.event.clear()
                if await self._buffer.read(session_id, cursor):
                    continue
                await local.event.wait()
            else:
                # 不是本进程在跑：只能靠运行权当存活信号。持有者已经不在（进程被 kill /
                # 重启）＝ 不会再有帧进来：直接收尾，别让**已经接上**的订阅者也跟着空转
                # （理由同 ``is_running``）
                if not await self._lock.held(session_id):
                    if self._wait_for_worker:
                        await asyncio.sleep(self._poll)
                        continue
                    logger.warning("本轮已无持有者，订阅收尾：%s", session_id)
                    return
                await asyncio.sleep(self._poll)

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
        if approval_id in self._approval_timers:
            return

        async def expire() -> None:
            try:
                deadline = datetime.fromisoformat(pending["expires_at"])
                await asyncio.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()))
                for _ in range(5):
                    try:
                        await self._approval_expiry_dispatch(
                            session, approval_id=approval_id, choice="deny"
                        )
                        return
                    except RunInProgress:
                        await asyncio.sleep(1)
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
        if choice not in {item["id"] for item in data["options"]}:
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
        local = self._runs.get(session_id)
        if local is not None and not local.done:
            return True
        if not await self._buffer.exists(session_id):
            return False
        if await self._buffer.is_done(session_id):
            return False
        # 缓冲还在、也没打 done，但**运行权不在了** ＝ 持有那一轮的进程已经死了（被 kill /
        # 重启）：不会再有人推进它，答案就是「没在跑」。只看缓冲会永远返回 True —— 实测撞到
        # 过一次：只剩 ``seq``（TTL 还有 29 分钟），界面一直显示「正在接续本轮」，
        # 订阅循环空转到 TTL 到期才自愈。
        if not await self._lock.held(session_id):
            logger.warning("本轮已无持有者（进程重启或被杀），按未在跑处理：%s", session_id)
            return False
        return True

    async def is_busy_for_archive(self, session_id: str, *, distributed: bool) -> bool:
        if await self.is_running(session_id):
            return True
        # In multi mode, an unavailable Redis lock must fail closed. A worker
        # can still own the workspace even when the gateway cannot see its buffer.
        return distributed and (
            not self._lock.cross_process or await self._lock.held(session_id)
        )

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
        key = run_buffer_key(session_id, run_id)
        if run_id is not None and await self._buffer.is_done(key):
            return
        await self._buffer.append(key, {"type": "error", "error": error})
        await self._buffer.append(key, {"type": "done"})
        await self._buffer.finish(key)

    async def cancel(self, session_id: str) -> bool:
        """终止并丢弃某会话的运行（会话被删时、用户点「终止」时调用）。

        返回**是否真有一轮在跑** —— 路由据此回 ``{"cancelled": false}``：重按一次、
        或者这一轮刚好自己跑完了，都不算错误。已在跑的订阅者会在 pump 的 ``finally``
        里收到 ``done``，流随之结束（取消不产 error 帧：那不是故障）。

        本进程在跑的立即 cancel；挂在别的 worker 上的只能留个终止标记，由那边在
        ``_watch`` 里轮询到之后自己取消（并自己清缓冲）。
        """
        local = self._runs.pop(session_id, None)
        if local is not None and local.task is not None and not local.task.done():
            local.task.cancel()
            if local.run_id is None:
                await self._buffer.clear(session_id)
            return True
        if await self._buffer.exists(session_id) and not await self._buffer.is_done(
            session_id
        ):
            await self._buffer.request_cancel(session_id)
            return True
        await self._buffer.clear(session_id)
        return False

    async def shutdown(self) -> None:
        """进程退出前收掉所有在跑的轮次，别让它们在后端已经拆池子时还去写库。"""
        tasks: list[asyncio.Task] = list(self._approval_timers.values())
        for timer in tasks:
            timer.cancel()
        sessions: list[Any] = []
        for session_id, run in list(self._runs.items()):
            if run.session is not None:
                sessions.append(run.session)
            if run.watcher is not None and not run.watcher.done():
                run.watcher.cancel()
            if run.task is not None and not run.task.done():
                run.task.cancel()
                tasks.append(run.task)
            if run.run_id is None:
                await self._buffer.clear(session_id)
            await self._lock.release(session_id)
        self._runs.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        capture = getattr(self._service, "capture_restart_recovery", None)
        if capture is not None:
            for session in sessions:
                await capture(session)
