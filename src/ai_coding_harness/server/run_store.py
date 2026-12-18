"""Per-run output replay and per-session execution locks."""

from __future__ import annotations

import logging
import os
import socket
import uuid
from typing import Any, Protocol

from ai_coding_harness.infra.redis_cache import RedisBacked

logger = logging.getLogger(__name__)


class RunBuffer(Protocol):
    """Per-run frames; the bare session key addresses its latest run."""

    async def latest_run_id(self, session_id: str) -> str | None: ...
    async def append(self, key: str, frame: dict[str, Any]) -> int: ...
    async def read(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]: ...
    async def read_wait(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]: ...
    async def exists(self, key: str) -> bool: ...
    async def is_done(self, key: str) -> bool: ...
    async def finish(self, key: str) -> None: ...
    async def request_cancel(self, key: str) -> None: ...
    async def cancel_requested(self, key: str) -> bool: ...


class RunOutputUnavailable(RuntimeError):
    """A run frame could not be delivered within the Redis retry budget."""


class RunCursorExpired(ValueError):
    """The requested run or some of its unread frames expired."""


class RunInProgress(RuntimeError):
    """Another execution already owns or is queued for this session."""


def run_buffer_key(session_id: str, run_id: str) -> str:
    return f"{session_id}:{run_id}"


class RunLock(Protocol):
    """一个会话的**运行权**：同一会话同一时刻只该有一个 worker 在跑。"""

    #: 这份实现是不是跨进程的。``WorkerRunHub`` 只给跨进程的那份挂「盯终止请求 + 续期」的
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
        永远等不到 ``done`` 的残留状态会一直骗人。
        """


async def has_running_output(buffer: RunBuffer, lock: RunLock, session_id: str) -> bool:
    if not await buffer.exists(session_id) or await buffer.is_done(session_id):
        return False
    if not await lock.held(session_id):
        logger.warning("本轮已无持有者（进程重启或被杀），按未在跑处理：%s", session_id)
        return False
    return True


async def request_output_cancel(buffer: RunBuffer, session_id: str, execution_id: str | None) -> bool:
    if execution_id is None:
        return False
    key = run_buffer_key(session_id, execution_id)
    if await buffer.is_done(key):
        return False
    await buffer.request_cancel(key)
    return True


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
