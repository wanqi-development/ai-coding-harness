"""Redis Streams adapter for replayable Agent output."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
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
local recorded = redis.call('GET', KEYS[3])
if recorded then return tonumber(recorded) end
local tail = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local seq = 1
if #tail > 0 then
    if cjson.decode(tail[1][2][2]).type == 'done' then return false end
    seq = tonumber(string.match(tail[1][1], '^%d+')) + 1
end
redis.call('XADD', KEYS[1], 'MAXLEN', ARGV[1], seq .. '-0', 'frame', ARGV[2])
redis.call('SET', KEYS[3], seq, 'EX', ARGV[5])
redis.call('EXPIRE', KEYS[1], ARGV[3])
redis.call('SET', KEYS[2], ARGV[4], 'EX', ARGV[3])
"""
_APPEND += Path(__file__).with_name("output_snapshot.lua").read_text(encoding="utf-8")
_APPEND += "\nreturn seq\n"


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

    async def append(self, key: str, frame: dict[str, Any]) -> int:
        resolved = await self._resolve(key)
        if resolved is None:
            raise RunCursorExpired(key)
        session_id, run_id = resolved.split(":", 1)
        # A lost reply is ambiguous: repeat the exact same operation ID.
        args = (
            _APPEND, 4, self._key(resolved, "frames"),
            self._key(session_id, "latest"), self._key(resolved, f"append:{uuid.uuid4().hex}"),
            self._key(resolved, "snapshot"),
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

    async def seed_snapshot(self, key: str, record: dict[str, Any] | None) -> None:
        """Keep the preceding paused output as the immutable base of a resume."""
        await self._redis.eval("""
            if redis.call('EXISTS', KEYS[1]) == 0 then
                redis.call('HSET', KEYS[1], 'base', ARGV[1], 'count', 0,
                    'last_seq', 0, 'complete', 1)
                redis.call('EXPIRE', KEYS[1], ARGV[2])
            end
        """, 1, self._key(key, "snapshot"), json.dumps(record, ensure_ascii=False), self._ttl)

    async def snapshot(self, key: str) -> dict[str, Any] | None:
        resolved = await self._resolve(key)
        if resolved is None:
            return None
        # HGETALL is one atomic read, including the covered sequence.
        raw = await self._redis.hgetall(self._key(resolved, "snapshot"))
        values = {
            k.decode() if isinstance(k, bytes) else k:
            v.decode() if isinstance(v, bytes) else v for k, v in raw.items()
        }
        if not values or values.get("complete") != "1" or values.get("valid", "1") != "1":
            return None
        return {
            "last_seq": int(values["last_seq"]),
            "record": json.loads(values.get("base", "null")),
            "events": [json.loads(values[f"event:{i}"]) for i in range(1, int(values["count"]) + 1)],
        }

    async def _read(
        self, key: str, after: int, *, wait_ms: int | None = None
    ) -> list[tuple[int, dict[str, Any]]]:
        resolved = await self._resolve(key)
        if resolved is None:
            raise RunCursorExpired(key)
        stream = self._key(resolved, "frames")
        if after > 0:
            tail = await self._redis.xrevrange(stream, count=1)
            if not tail or after > int(tail[0][0].split(b"-" if isinstance(tail[0][0], bytes) else "-")[0]):
                raise RunCursorExpired(key)
        elif wait_ms is None and not await self._redis.exists(stream):
            raise RunCursorExpired(key)
        rows = await self._redis.xread({stream: f"{after}-0"}, count=256, block=wait_ms)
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
        return bool(resolved and await self._redis.exists(self._key(resolved, "frames")))

    async def is_done(self, key: str) -> bool:
        resolved = await self._resolve(key)
        if resolved is None:
            return True
        tail = await self._redis.xrevrange(self._key(resolved, "frames"), count=1)
        if not tail:
            return False
        fields = tail[0][1]
        return json.loads(fields.get("frame") or fields[b"frame"]).get("type") == "done"

    async def finish(self, key: str) -> None:
        resolved = await self._resolve(key)
        if resolved and not await self.is_done(resolved):
            await self.append(resolved, {"type": "done"})

    async def request_cancel(self, key: str) -> None:
        resolved = await self._resolve(key)
        if resolved:
            await self._redis.set(self._key(resolved, "cancel"), "1", ex=self._ttl)

    async def cancel_requested(self, key: str) -> bool:
        resolved = await self._resolve(key)
        return bool(resolved and await self._redis.exists(self._key(resolved, "cancel")))
