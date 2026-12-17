"""Redis Streams adapter for replayable Agent output."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

from redis.exceptions import AuthenticationError, AuthorizationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ai_coding_harness.server.run_store import (
    RunCursorExpired,
    RunOutputUnavailable,
    run_buffer_key,
)

logger = logging.getLogger(__name__)
_APPEND_RETRY_DELAYS = (0.2, 0.4, 0.8)
_APPEND_TIMEOUT = 5.0
_APPEND_DEDUP_TTL = 15

# Allocate the sequence and publish within one atomic broker operation. Explicit
# IDs keep the application cursor contiguous, including after stream trimming.
_APPEND = """
local recorded = redis.call('GET', KEYS[4])
if recorded then return tonumber(recorded) end
if redis.call('GET', KEYS[1]) ~= 'open' then return false end
local tail = redis.call('XREVRANGE', KEYS[2], '+', '-', 'COUNT', 1)
local seq = 1
if #tail > 0 then seq = tonumber(string.match(tail[1][1], '^%d+')) + 1 end
redis.call('XADD', KEYS[2], 'MAXLEN', ARGV[1], seq .. '-0', 'frame', ARGV[2])
redis.call('SET', KEYS[4], seq, 'EX', ARGV[5])
redis.call('EXPIRE', KEYS[1], ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[3])
if redis.call('GET', KEYS[3]) == ARGV[4] then
    redis.call('EXPIRE', KEYS[3], ARGV[3])
end
return seq
"""


class RedisStreamRunBuffer:
    def __init__(
        self, client: Any, *, prefix: str, ttl_seconds: int, max_frames: int
    ) -> None:
        self._redis = client
        self._prefix = prefix
        self._ttl = max(1, ttl_seconds)
        self._max = max(1, max_frames)

    def _key(self, key: str, part: str) -> str:
        session_id, _, run_id = key.partition(":")
        return f"{self._prefix}output:{{{session_id}}}:{run_id}:{part}"

    async def latest_run_id(self, session_id: str) -> str | None:
        value = await self._redis.get(self._key(session_id, "latest"))
        return value.decode() if isinstance(value, bytes) else value

    async def _resolve(self, key: str) -> str | None:
        if ":" in key:
            return key
        run_id = await self.latest_run_id(key)
        return run_buffer_key(key, run_id) if run_id else None

    async def open(self, session_id: str, *, execution_id: str | None = None) -> str:
        run_id = execution_id or uuid.uuid4().hex
        key = run_buffer_key(session_id, run_id)
        pipe = self._redis.pipeline(transaction=True)
        pipe.set(self._key(key, "state"), "open", ex=self._ttl)
        pipe.set(self._key(session_id, "latest"), run_id, ex=self._ttl)
        await pipe.execute()
        return run_id

    async def append(self, key: str, frame: dict[str, Any]) -> int:
        resolved = await self._resolve(key)
        if resolved is None:
            raise RunCursorExpired(key)
        session_id, run_id = resolved.split(":", 1)
        # A lost reply is ambiguous: repeat the exact same operation ID.
        args = (
            _APPEND, 4, self._key(resolved, "state"), self._key(resolved, "frames"),
            self._key(session_id, "latest"), self._key(resolved, f"append:{uuid.uuid4().hex}"),
            self._max, json.dumps(frame, ensure_ascii=False), self._ttl, run_id, _APPEND_DEDUP_TTL,
        )
        try:
            async with asyncio.timeout(_APPEND_TIMEOUT):
                for delay in (*_APPEND_RETRY_DELAYS, None):
                    try:
                        seq = await self._redis.eval(*args)
                        break
                    except (AuthenticationError, AuthorizationError):
                        raise
                    except (RedisConnectionError, RedisTimeoutError) as exc:
                        if delay is None:
                            raise RunOutputUnavailable(resolved) from exc
                        logger.warning("Redis 写入输出帧失败，%.1f 秒后重试：run=%s", delay, resolved)
                        await asyncio.sleep(delay)
        except TimeoutError as exc:
            raise RunOutputUnavailable(resolved) from exc
        if not seq:
            raise RunCursorExpired(resolved)
        return int(seq)

    async def _read(
        self, key: str, after: int, *, wait_ms: int | None = None
    ) -> list[tuple[int, dict[str, Any]]]:
        resolved = await self._resolve(key)
        if resolved is None or not await self.exists(resolved):
            raise RunCursorExpired(key)
        rows = await self._redis.xread(
            {self._key(resolved, "frames"): f"{after}-0"}, count=256, block=wait_ms
        )
        events = []
        for _, messages in rows:
            for msg_id, fields in messages:
                if isinstance(msg_id, bytes):
                    msg_id = msg_id.decode()
                seq = int(msg_id.split("-", 1)[0])
                if seq != after + len(events) + 1:
                    raise RunCursorExpired(resolved)
                events.append((seq, json.loads(fields.get("frame") or fields[b"frame"])))
        return events

    async def read(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]:
        return await self._read(key, after)

    async def read_wait(self, key: str, after: int) -> list[tuple[int, dict[str, Any]]]:
        return await self._read(key, after, wait_ms=1000)

    async def exists(self, key: str) -> bool:
        resolved = await self._resolve(key)
        return bool(resolved and await self._redis.exists(self._key(resolved, "state")))

    async def is_done(self, key: str) -> bool:
        resolved = await self._resolve(key)
        if resolved is None:
            return True
        return await self._redis.get(self._key(resolved, "state")) not in ("open", b"open")

    async def finish(self, key: str) -> None:
        resolved = await self._resolve(key)
        if resolved:
            await self._redis.set(self._key(resolved, "state"), "done", keepttl=True, xx=True)

    async def request_cancel(self, key: str) -> None:
        resolved = await self._resolve(key)
        if resolved:
            await self._redis.set(self._key(resolved, "cancel"), "1", ex=self._ttl)

    async def cancel_requested(self, key: str) -> bool:
        resolved = await self._resolve(key)
        return bool(resolved and await self._redis.exists(self._key(resolved, "cancel")))
