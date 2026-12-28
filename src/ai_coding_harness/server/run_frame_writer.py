"""Serialize buffered frame writes and the per-run text flush timer."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .run_store import RunBuffer
from .text_batch import TextFrameBatcher

logger = logging.getLogger(__name__)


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
        self._timer_error: Exception | None = None

    async def _append(self, frames: list[dict[str, Any]]) -> None:
        for frame in frames:
            await self._buffer.append(self._key, frame)

    async def _flush_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self._lock:
            try:
                await self._append(self._batcher.flush())
            except Exception as exc:  # noqa: BLE001 - propagate the timer error on push/flush
                # Propagate the timer failure on the producer's next push/flush.
                self._timer_error = exc

    def _check_timer(self) -> None:
        if self._timer_error is not None:
            raise self._timer_error

    def _cancel_timer(self) -> None:
        if self._timer is not None and not self._timer.done():
            self._timer.cancel()

    async def push(self, frame: dict[str, Any]) -> None:
        async with self._lock:
            self._check_timer()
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
            self._check_timer()
            self._cancel_timer()
            await self._append(self._batcher.flush())

    async def close(self) -> None:
        """Stop the timer without committing any pending text (e.g. on cancel)."""
        if self._timer is not None:
            self._cancel_timer()
            await asyncio.gather(self._timer, return_exceptions=True)
            self._timer = None
        self._batcher.flush()

    async def invalidate_snapshot(self) -> None:
        """Notify subscribers that live delivery has a gap, without stopping the Agent."""
        try:
            await self._buffer.append(self._key, {"type": "stream_reset"})
        except Exception:
            logger.warning("无法标记输出快照缺帧：%s", self._key, exc_info=True)


class QueuedRunOutput:
    """Best-effort frames, with explicit delivery barriers for workspace notices."""

    def __init__(self, writer: RunFrameWriter, *, capacity: int = 256) -> None:
        self._writer = writer
        self._queue: asyncio.Queue[dict[str, Any] | tuple[str, asyncio.Future[None]] | None] = asyncio.Queue(maxsize=capacity)
        self._task = asyncio.create_task(self._consume())
        self._aborted = False

    def offer(self, frame: dict[str, Any]) -> None:
        if self._task.done() or self._task.cancelling():
            return
        try:
            self._queue.put_nowait(frame)
        except asyncio.QueueFull:
            # A gap cannot be represented as a successful contiguous SSE stream.
            logger.warning("输出队列已满，停止本轮直播；会话继续执行并落库")
            self._task.cancel()

    async def notice(self, message: str) -> bool:
        ack = asyncio.get_running_loop().create_future()
        try:
            self._queue.put_nowait((message, ack))
        except asyncio.QueueFull:
            return False
        done, _ = await asyncio.wait({ack, self._task}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        return ack in done

    async def _consume(self) -> None:
        complete = False
        try:
            while (frame := await self._queue.get()) is not None:
                if isinstance(frame, tuple):
                    message, ack = frame
                    await self._writer.push({"type": "progress_text", "content": message})
                    await self._writer.flush()
                    ack.set_result(None)
                else:
                    await self._writer.push(frame)
            await self._writer.flush()
            complete = True
        except Exception:
            logger.exception("直播输出写入失败；会话继续执行并落库")
        finally:
            await self._writer.close()
            if not complete and not self._aborted:
                await self._writer.invalidate_snapshot()

    async def finish(self) -> None:
        """Drain only after execution has returned, and never wait indefinitely."""
        if not self._task.done() and not self._task.cancelling():
            try:
                async with asyncio.timeout(6):
                    await self._queue.put(None)
                    await asyncio.shield(self._task)
            except TimeoutError:
                logger.warning("直播输出收尾超时，保留数据库中的本轮回复")
                self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def abort(self) -> None:
        self._aborted = True
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
