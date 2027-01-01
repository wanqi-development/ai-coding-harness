"""Memory doubles for execution and replay tests that do not run Redis."""

from __future__ import annotations

import asyncio
import copy
import uuid
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from ai_coding_harness.server.run_store import RunCursorExpired, run_buffer_key


@dataclass
class _MemoryRun:
    frames: deque[dict[str, Any]]
    seq: int = 0
    done: bool = False
    cancel: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    snapshot_frames: list[dict[str, Any]] = field(default_factory=list)
    base: dict[str, Any] | None = None
    snapshot_complete: bool = True


class MemoryRunBuffer:
    """Inline replay, retained until TTL after completion, never across process restarts."""

    def __init__(self, *, ttl_seconds: float = 3600, max_frames: int = 2000) -> None:
        self._ttl = max(0.001, ttl_seconds)
        self._max_frames = max(1, max_frames)
        self._runs: dict[str, _MemoryRun] = {}
        self._latest: dict[str, str] = {}

    async def open(self, session_id: str, *, execution_id: str | None = None) -> str:
        run_id = execution_id or uuid.uuid4().hex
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
        if ":" in key and key not in self._runs:
            session_id, execution_id = key.split(":", 1)
            await self.open(session_id, execution_id=execution_id)
        run = self._require_run(key)
        if run.done:
            raise RunCursorExpired(key)
        run.seq += 1
        run.frames.append(frame)
        run.snapshot_frames.append(copy.deepcopy(frame))
        if frame.get("type") == "stream_reset":
            run.snapshot_complete = False
        run.changed.set()
        return run.seq

    async def seed_snapshot(self, key: str, record: dict[str, Any] | None) -> None:
        if key not in self._runs:
            session_id, execution_id = key.split(":", 1)
            await self.open(session_id, execution_id=execution_id)
            self._runs[key].base = copy.deepcopy(record)

    async def snapshot(self, key: str) -> dict[str, Any] | None:
        run = self._runs.get(self._resolve(key))
        if run is None or not run.snapshot_complete:
            return None
        return copy.deepcopy({"last_seq": run.seq, "record": run.base, "events": run.snapshot_frames})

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
        if key not in self._runs and after == 0:
            await asyncio.sleep(0.01)
            if key not in self._runs:
                return []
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


@dataclass
class MemoryLease:
    held: set[str]
    session_id: str

    async def check(self) -> None:
        assert self.session_id in self.held

    async def release(self) -> None:
        self.held.discard(self.session_id)


class MemoryRunLock:
    """Reserve the session even while start() is awaiting the approval lookup."""

    cross_process = False

    def __init__(self) -> None:
        self._held: set[str] = set()

    async def acquire(self, session_id: str, *, on_lost=None) -> MemoryLease | None:
        if session_id in self._held:
            return None
        self._held.add(session_id)
        return MemoryLease(self._held, session_id)

    async def held(self, session_id: str) -> bool:
        return session_id in self._held
