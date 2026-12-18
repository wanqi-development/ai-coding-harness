"""Session leases with one redis-py lock and watchdog per acquisition."""

import asyncio
import logging
from collections.abc import Callable
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.lock import Lock
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import LockNotOwnedError, RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ai_coding_harness.server.run_store import LeaseLost

logger = logging.getLogger(__name__)


class RedisLease:
    def __init__(
        self, lock: Lock, *, started: float, ttl: float, guard: float, on_lost: Callable[[], None],
    ) -> None:
        self._lock = lock
        self._interval = ttl / 4
        self._guard = guard
        self._on_lost = on_lost
        self._deadline = started + 3 * self._interval
        self._watchdog = asyncio.create_task(self._watch(started), name=f"watchdog:{lock.name}")

    async def _watch(self, started: float) -> None:
        # Count from the request start, not the reply. Reserve the last quarter
        # of each TTL for stopping the agent before another holder can enter.
        loop = asyncio.get_running_loop()
        delay = max(0, started + self._interval - loop.time())
        try:
            while True:
                deadline = self._deadline
                await asyncio.sleep(delay)
                attempt = loop.time()
                if attempt >= deadline:
                    break
                try:
                    async with asyncio.timeout_at(min(deadline, attempt + self._guard)):
                        # redis-py atomically checks the token and resets the TTL.
                        await self._lock.reacquire()
                except LockNotOwnedError:
                    break
                except (RedisConnectionError, RedisTimeoutError, TimeoutError):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    delay = min(1.0, self._interval / 4, remaining)
                    continue
                if loop.time() >= deadline:
                    break
                started = attempt
                self._deadline = started + 3 * self._interval
                delay = max(0, started + self._interval - loop.time())
        except Exception:
            logger.exception("执行锁续期异常：%s", self._lock.name)
        logger.warning("无法确认执行锁所有权，停止执行：%s", self._lock.name)
        self._deadline = 0
        self._on_lost()

    async def check(self) -> None:
        """Reject stale work even when the watchdog has not polled yet."""
        loop = asyncio.get_running_loop()
        if loop.time() < self._deadline:
            async with asyncio.timeout_at(min(self._deadline, loop.time() + self._guard)):
                if await self._lock.owned() and loop.time() < self._deadline:
                    return
        raise LeaseLost(self._lock.name)

    async def release(self) -> None:
        self._watchdog.cancel()
        await asyncio.gather(self._watchdog, return_exceptions=True)
        try:
            async with asyncio.timeout(self._guard):
                await self._lock.release()
        except LockNotOwnedError:
            pass  # Expired or replaced. Never delete a different holder's lock.
        except (RedisError, TimeoutError):
            logger.warning("执行锁释放失败，等待 TTL 到期：%s", self._lock.name, exc_info=True)


class RedisRunLock:
    cross_process = True

    def __init__(
        self, client: Redis, *, prefix: str = "harness:", ttl_seconds: float = 120, guard_seconds: float = 15,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("RUN_LOCK_TTL_SECONDS must be positive")
        self._redis = client
        self._prefix = prefix
        self._ttl = ttl_seconds
        self._guard = min(guard_seconds, ttl_seconds / 4) if guard_seconds > 0 else ttl_seconds / 4

    def _key(self, session_id: str) -> str:
        return f"{self._prefix}run:{session_id}:lock"

    async def acquire(self, session_id: str, *, on_lost: Callable[[], None]) -> RedisLease | None:
        lock = self._redis.lock(self._key(session_id), timeout=self._ttl, blocking=False, thread_local=False)
        started = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(self._guard):
                if not await lock.acquire(token=uuid4().hex.encode()):
                    return None
        except (RedisError, TimeoutError):
            logger.warning("无法获取执行锁：%s", session_id, exc_info=True)
            return None
        return RedisLease(lock, started=started, ttl=self._ttl, guard=self._guard, on_lost=on_lost)

    async def held(self, session_id: str) -> bool:
        try:
            async with asyncio.timeout(self._guard):
                return bool(await self._redis.exists(self._key(session_id)))
        except (RedisError, TimeoutError):
            logger.warning("无法确认执行锁是否释放：%s", session_id, exc_info=True)
            return True
