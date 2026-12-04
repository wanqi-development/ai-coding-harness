"""Serialize buffered frame writes and the per-run text flush timer."""

from __future__ import annotations

import asyncio
from typing import Any

from .run_store import RunBuffer
from .text_batch import TextFrameBatcher


class RunFrameWriter:
    """Own only frame batching; the hub owns run completion and locking."""

    def __init__(
        self,
        buffer: RunBuffer,
        key: str,
        *,
        max_chars: int,
        flush_seconds: float,
    ) -> None:
        self._buffer = buffer
        self._key = key
        self._batcher = TextFrameBatcher(max_chars=max_chars, flush_seconds=flush_seconds)
        self._lock = asyncio.Lock()
        self._timer: asyncio.Task[None] | None = None

    async def _append(self, frames: list[dict[str, Any]]) -> None:
        for frame in frames:
            await self._buffer.append(self._key, frame)

    async def _flush_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self._lock:
            await self._append(self._batcher.flush())

    def _cancel_timer(self) -> None:
        if self._timer is not None and not self._timer.done():
            self._timer.cancel()

    async def push(self, frame: dict[str, Any]) -> None:
        async with self._lock:
            await self._append(self._batcher.push(frame))
            delay = self._batcher.flush_delay()
            if delay is None:
                self._cancel_timer()
            elif self._timer is None or self._timer.done() or self._timer.cancelling():
                self._timer = asyncio.create_task(
                    self._flush_after(delay),
                    name=f"flush-text:{self._key}",
                )

    async def flush(self) -> None:
        async with self._lock:
            self._cancel_timer()
            await self._append(self._batcher.flush())

    async def close(self) -> None:
        """Stop the timer without committing any pending text (e.g. on cancel)."""
        if self._timer is not None:
            self._cancel_timer()
            await asyncio.gather(self._timer, return_exceptions=True)
            self._timer = None
        self._batcher.flush()
