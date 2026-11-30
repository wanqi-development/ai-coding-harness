"""Redis Streams adapter for replayable Agent output."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ai_coding_harness.server.run_store import RunCursorExpired, run_buffer_key

# Allocate the sequence and publish within one atomic broker operation. Explicit
# IDs keep the application cursor contiguous, including after stream trimming.
_APPEND = """
if redis.call('GET', KEYS[1]) ~= 'open' then return false end
local tail = redis.call('XREVRANGE', KEYS[2], '+', '-', 'COUNT', 1)
local seq = 1
if #tail > 0 then seq = tonumber(string.match(tail[1][1], '^%d+')) + 1 end
redis.call('XADD', KEYS[2], 'MAXLEN', ARGV[1], seq .. '-0', 'frame', ARGV[2])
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

    async def open(self, session_id: str) -> str:
        run_id = uuid.uuid4().hex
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
        seq = await self._redis.eval(
            _APPEND, 3, self._key(resolved, "state"), self._key(resolved, "frames"),
            self._key(session_id, "latest"), self._max,
            json.dumps(frame, ensure_ascii=False), self._ttl, run_id,
        )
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

    async def clear(self, key: str) -> None:
        # A completed run stays readable until retention expires.
        await self.finish(key)

    async def request_cancel(self, key: str) -> None:
        resolved = await self._resolve(key)
        if resolved:
            await self._redis.set(self._key(resolved, "cancel"), "1", ex=self._ttl)

    async def cancel_requested(self, key: str) -> bool:
        resolved = await self._resolve(key)
        return bool(resolved and await self._redis.exists(self._key(resolved, "cancel")))
