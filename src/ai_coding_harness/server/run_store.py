"""Per-run output replay and per-session execution locks."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class RunBuffer(Protocol):
    """Per-run frames; the bare session key addresses its latest run."""

    async def latest_run_id(self, session_id: str) -> str | None: ...
    async def append(self, key: str, frame: dict[str, Any]) -> int: ...
    async def seed_snapshot(self, key: str, record: dict[str, Any] | None) -> None: ...
    async def snapshot(self, key: str) -> dict[str, Any] | None: ...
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


class LeaseLost(RuntimeError):
    """The current holder can no longer prove ownership."""


class RunLease(Protocol):
    async def check(self) -> None: ...
    async def release(self) -> None: ...


class RunLock(Protocol):
    cross_process: bool

    async def acquire(self, session_id: str, *, on_lost: Callable[[], None]) -> RunLease | None: ...
    async def held(self, session_id: str) -> bool: ...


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
