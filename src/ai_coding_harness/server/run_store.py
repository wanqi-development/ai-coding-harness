"""Per-run output replay and per-session execution locks."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Protocol

from ai_coding_harness.infra.redis_cache import RedisBacked

logger = logging.getLogger(__name__)


class RunBuffer(Protocol):
    """Per-run frames; the bare session key addresses its latest run."""

    async def open(self, session_id: str) -> str: ...
    async def latest_run_id(self, session_id: str) -> str | None: ...
    async def append(self, key: str, frame: dict[str, Any]) -> int: ...
    async def read(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]: ...
    async def read_wait(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]: ...
    async def exists(self, key: str) -> bool: ...
    async def is_done(self, key: str) -> bool: ...
    async def finish(self, key: str) -> None: ...
    async def request_cancel(self, key: str) -> None: ...
    async def cancel_requested(self, key: str) -> bool: ...


class RunCursorExpired(ValueError):
    """The requested run or some of its unread frames expired."""


def run_buffer_key(session_id: str, run_id: str) -> str:
    return f"{session_id}:{run_id}"


class RunLock(Protocol):
    """一个会话的**运行权**：同一会话同一时刻只该有一个 worker 在跑。"""

    #: 这份实现是不是跨进程的。``RunHub`` 只给跨进程的那份挂「盯终止请求 + 续期」的
    #: 后台任务：进程内的取消本来就够快，多一个 0.2s 的轮询只是白忙。
    cross_process: bool

    async def acquire(self, session_id: str) -> bool:
        """抢运行权；已被别人持有返回 ``False``。"""

    async def renew(self, session_id: str) -> bool:
        """续期（长轮次用）；已经不属于自己时返回 ``False``。"""

    async def release(self, session_id: str) -> None:
        """放手。"""

    async def held(self, session_id: str) -> bool:
        """**现在**有没有人持有这份运行权（谁持有都算）。

        给「这一轮还有人推进吗」当存活信号：运行权带 TTL 且由持有者定期续期，持有者进程被
        kill / 重启之后锁最多一个 TTL 就没了 —— 而缓冲只是数据、没有心跳，有 ``seq`` 但
        永远等不到 ``done`` 的残留状态会一直骗人（见 ``RunHub.is_running`` 的注释）。
        """


@dataclass
class _MemoryRun:
    frames: deque[dict[str, Any]]
    seq: int = 0
    done: bool = False
    cancel: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class MemoryRunBuffer:
    """Inline replay, retained until TTL after completion, never across process restarts."""

    def __init__(self, *, ttl_seconds: float = 3600, max_frames: int = 2000) -> None:
        self._ttl = max(0.001, ttl_seconds)
        self._max_frames = max(1, max_frames)
        self._runs: dict[str, _MemoryRun] = {}
        self._latest: dict[str, str] = {}

    async def open(self, session_id: str) -> str:
        run_id = uuid.uuid4().hex
        self._runs[run_buffer_key(session_id, run_id)] = _MemoryRun(
            frames=deque(maxlen=self._max_frames),
        )
        self._latest[session_id] = run_id
        return run_id

    async def latest_run_id(self, session_id: str) -> str | None:
        return self._latest.get(session_id)

    def _resolve(self, key: str) -> str:
        if ":" in key:
            return key
        run_id = self._latest.get(key)
        return run_buffer_key(key, run_id) if run_id is not None else key

    def _require_run(self, key: str) -> _MemoryRun:
        run = self._runs.get(self._resolve(key))
        if run is None:
            raise RunCursorExpired(key)
        return run

    async def append(self, key: str, frame: dict[str, Any]) -> int:
        run = self._require_run(key)
        if run.done:
            raise RunCursorExpired(key)
        run.seq += 1
        run.frames.append(frame)
        run.changed.set()
        return run.seq

    @staticmethod
    def _read(run: _MemoryRun, key: str, after: int) -> list[tuple[int, dict[str, Any]]]:
        trimmed = run.seq - len(run.frames)
        if after < trimmed or after > run.seq:
            raise RunCursorExpired(key)
        # A live subscriber normally wants only a small suffix; don't scan the history.
        unread = list(islice(reversed(run.frames), run.seq - after))
        return list(enumerate(reversed(unread), after + 1))

    async def read(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]:
        return self._read(self._require_run(key), key, after)

    async def read_wait(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]:
        # Pin the run before waiting even when the caller uses a bare session key.
        key = self._resolve(key)
        while True:
            run = self._require_run(key)
            frames = self._read(run, key, after)
            if frames or run.done:
                return frames
            # No await between the last read and clearing the event.
            run.changed.clear()
            await run.changed.wait()

    async def exists(self, key: str) -> bool:
        return self._resolve(key) in self._runs

    async def is_done(self, key: str) -> bool:
        run = self._runs.get(self._resolve(key))
        return run is None or run.done

    async def finish(self, key: str) -> None:
        key = self._resolve(key)
        run = self._runs.get(key)
        if run is not None and not run.done:
            run.done = True
            run.changed.set()
            asyncio.get_running_loop().call_later(self._ttl, self._expire, key)

    def _expire(self, key: str) -> None:
        self._runs.pop(key, None)
        session_id, _, run_id = key.partition(":")
        if self._latest.get(session_id) == run_id:
            self._latest.pop(session_id, None)

    async def request_cancel(self, key: str) -> None:
        run = self._runs.get(self._resolve(key))
        if run is not None:
            run.cancel = True

    async def cancel_requested(self, key: str) -> bool:
        run = self._runs.get(self._resolve(key))
        return bool(run is not None and run.cancel)


class MemoryRunLock:
    """Reserve the session even while start() is awaiting the approval lookup."""

    cross_process = False

    def __init__(self) -> None:
        self._held: set[str] = set()

    async def acquire(self, session_id: str) -> bool:
        if session_id in self._held:
            return False
        self._held.add(session_id)
        return True

    async def renew(self, session_id: str) -> bool:
        return session_id in self._held

    async def release(self, session_id: str) -> None:
        self._held.discard(session_id)

    async def held(self, session_id: str) -> bool:
        return session_id in self._held


class RedisRunLock(RedisBacked):
    """Redis 上的运行权：``SET NX EX`` + 续期。

    **已知的窄缝**（写在这里，免得下次有人以为它严丝合缝）：续期是「``GET`` 看一眼是不是
    我的 → ``EXPIRE``」两条命令，之间理论上可能刚好过期并被另一个 worker 抢走，于是我们
    把**别人**的锁续了一次。后果是那个 worker 的接管被推迟（最多一个 TTL），不会更糟 ——
    要严丝合缝得引 Lua 脚本或 fencing token，按当前用法不值这个复杂度。同理，持有者进程
    被 kill 之后锁最多存活一个 TTL（默认 120s），这就是「进程挂了」的兜底。
    """

    cross_process = True

    def __init__(
        self,
        client: Any,
        *,
        prefix: str = "harness:",
        ttl_seconds: int = 120,
        owner: str | None = None,
        cooldown_seconds: float = 60.0,
        guard_seconds: float = 15.0,
    ) -> None:
        super().__init__(
            client,
            what="会话运行权",
            cooldown_seconds=cooldown_seconds,
            guard_seconds=guard_seconds,
        )
        self._prefix = prefix
        self._ttl = ttl_seconds
        self._owner = owner or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    def _key(self, session_id: str) -> str:
        return f"{self._prefix}run:{session_id}:lock"

    async def acquire(self, session_id: str) -> bool:
        async def primary() -> bool:
            return bool(
                await self._redis.set(
                    self._key(session_id), self._owner, nx=True, ex=self._ttl
                )
            )

        async def fallback() -> bool:
            # 降级＝退回单进程语义：本地注册表已经在上面拦过一道，这里放行
            return True

        return await self.run(primary, fallback)

    async def renew(self, session_id: str) -> bool:
        async def primary() -> bool:
            if await self._redis.get(self._key(session_id)) != self._owner:
                return False
            await self._redis.expire(self._key(session_id), self._ttl)
            return True

        return await self.run(primary, _true)

    async def release(self, session_id: str) -> None:
        async def primary() -> None:
            if await self._redis.get(self._key(session_id)) == self._owner:
                await self._redis.delete(self._key(session_id))

        await self.run(primary, _noop)

    async def held(self, session_id: str) -> bool:
        async def primary() -> bool:
            return bool(await self._redis.exists(self._key(session_id)))

        # Redis 不可用时没有证据确认租约已释放，不能据此报告「无人持有」。
        async def fallback() -> bool:
            return True

        return await self.run(primary, fallback)


async def _noop() -> None:
    return None


async def _true() -> bool:
    return True
