"""Read one bounded history and follow appended log records for an SSE subscriber."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from ai_coding_harness.observability.log_tail import LogFilter, LogLine, LogSlice

POLL_SECONDS = 0.5
READ_BYTES = 64 * 1024
# Leave room in 16 KiB for the SSE fields and the file cursor. Escape Unicode
# before splitting so the limit is in bytes and fragments can be joined verbatim.
PAYLOAD_BYTES = 15 * 1024


@dataclass(frozen=True)
class FileOffset:
    device: int
    inode: int
    size: int
    timestamp: str = ""

    def matches(self, stat: os.stat_result) -> bool:
        return (self.device, self.inode) == (stat.st_dev, stat.st_ino)


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None


class SessionLogStream:
    def __init__(
        self, paths: Sequence[Path], selection: LogFilter, *, limit: int, backups: int,
    ) -> None:
        self._paths = paths
        self._selection = selection
        self._limit = limit
        self._backups = backups
        self._positions: list[FileOffset | None] = [None] * len(paths)
        self._total = 0
        self._scope = hashlib.sha256(repr((selection, limit)).encode()).hexdigest()[:16]

    def resume(self, cursor: str | None) -> bool:
        if not cursor or len(cursor) > 1024:
            return False
        try:
            scope, total, offsets = json.loads(base64.urlsafe_b64decode(cursor))
            if scope != self._scope or type(total) is not int or total < 0:
                return False
            if not isinstance(offsets, list) or len(offsets) != len(self._paths):
                return False
            positions = []
            for offset in offsets:
                if offset is None:
                    positions.append(None)
                    continue
                device, inode, size, timestamp = offset
                if any(type(number) is not int or number < 0 for number in (device, inode, size)):
                    return False
                if not isinstance(timestamp, str) or len(timestamp) > 19:
                    return False
                positions.append(FileOffset(device, inode, size, timestamp))
        except (ValueError, TypeError, binascii.Error):
            return False
        self._positions = positions
        self._total = total
        return True

    def cursor(self) -> str:
        offsets = [
            [item.device, item.inode, item.size, item.timestamp] if item else None
            for item in self._positions
        ]
        data = json.dumps([self._scope, self._total, offsets], separators=(",", ":"))
        return base64.urlsafe_b64encode(data.encode()).decode()

    def _read(
        self, path: Path, stat: os.stat_result, position: FileOffset | None,
        collect: Callable[[LogLine], None], *, budget: int | None = None,
    ) -> FileOffset | None:
        offset = position.size if position else 0
        timestamp = position.timestamp if position else ""
        end = stat.st_size if budget is None else min(stat.st_size, offset + budget)
        if offset == end:
            return FileOffset(stat.st_dev, stat.st_ino, offset, timestamp)
        try:
            with path.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                if (opened.st_dev, opened.st_ino) != (stat.st_dev, stat.st_ino):
                    return None
                handle.seek(offset)
                while offset < end:
                    raw = handle.readline(stat.st_size - offset)
                    if not raw.endswith(b"\n"):
                        break  # Retry the entire record when its newline arrives.
                    offset += len(raw)
                    line, timestamp = self._selection.parse(
                        raw.decode("utf-8", errors="replace").rstrip("\r\n"), timestamp,
                    )
                    if line is not None:
                        collect(line)
        except FileNotFoundError:
            return None
        return FileOffset(stat.st_dev, stat.st_ino, offset, timestamp)

    def snapshot(self) -> LogSlice:
        total = 0
        lines: list[LogLine] = []
        for index, path in enumerate(self._paths):
            stat = _stat(path)
            tail: deque[LogLine] = deque(maxlen=self._limit)

            def collect(line: LogLine, *, tail: deque[LogLine] = tail) -> None:
                nonlocal total
                total += 1
                tail.append(line)

            self._positions[index] = self._read(path, stat, None, collect) if stat else None
            lines.extend(tail)
        self._total = total
        return LogSlice(total, sorted(lines, key=lambda line: line.ts)[-self._limit:])

    def _files_since(
        self, path: Path, position: FileOffset | None,
    ) -> list[tuple[Path, os.stat_result]] | None:
        current = _stat(path)
        files = [(path, current)] if current else []
        if position is None or (current is not None and position.matches(current)):
            return files
        for number in range(1, self._backups + 1):
            backup = path.with_name(f"{path.name}.{number}")
            if stat := _stat(backup):
                files.append((backup, stat))
                if position.matches(stat):
                    return list(reversed(files))
        # During a rollover the current name can briefly be absent.
        return None if current else []

    def poll(self) -> LogSlice | None:
        """Read a bounded amount per file. None tells the caller to rebase on a snapshot."""
        lines: list[LogLine] = []
        for index, path in enumerate(self._paths):
            position = self._positions[index]
            files = self._files_since(path, position)
            if files is None:
                return None
            budget = READ_BYTES
            for file_index, (candidate, stat) in enumerate(files):
                if position is not None and not position.matches(stat):
                    position = None
                start = position.size if position else 0
                if start > stat.st_size:
                    return None
                position = self._read(candidate, stat, position, lines.append, budget=budget)
                if position is None:
                    return None
                self._positions[index] = position
                budget -= position.size - start
                # An incomplete line on the current file can still finish. On a
                # retired file only a complete record is eligible for replay.
                if budget <= 0 or (file_index == len(files) - 1 and position.size < stat.st_size):
                    break
        self._total += len(lines)
        return LogSlice(self._total, sorted(lines, key=lambda line: line.ts))


def _frames(
    event: str, page: LogSlice, cursor: str, clean: Callable[[str], str],
) -> Iterator[dict[str, str | int]]:
    lines = [{key: clean(value) for key, value in asdict(line).items()} for line in page.lines]
    data = json.dumps({"total": page.total, "lines": lines}, ensure_ascii=True, separators=(",", ":"))
    for start in range(0, len(data), PAYLOAD_BYTES):
        fragment = data[start:start + PAYLOAD_BYTES]
        if start + PAYLOAD_BYTES < len(data):
            yield {"event": "log_chunk", "data": fragment}
        else:
            yield {"event": event, "data": fragment, "id": cursor, "retry": 2000}


async def stream_session_logs(
    stream: SessionLogStream, cursor: str | None, clean: Callable[[str], str],
) -> AsyncIterator[dict[str, str | int]]:
    async def history():
        page = await asyncio.to_thread(stream.snapshot)
        return _frames("snapshot", page, stream.cursor(), clean)

    if not stream.resume(cursor):
        for frame in await history():
            yield frame
    while True:
        await asyncio.sleep(POLL_SECONDS)
        page = await asyncio.to_thread(stream.poll)
        if page is None:
            for frame in await history():
                yield frame
        elif page.lines:
            for index, frame in enumerate(_frames("append", page, stream.cursor(), clean)):
                if index:
                    await asyncio.sleep(POLL_SECONDS)
                yield frame
