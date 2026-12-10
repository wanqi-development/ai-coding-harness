"""Bounded, best-effort execution audit persistence."""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import insert, update

from ai_coding_harness.db import Database
from ai_coding_harness.db.execution_summary import summarize_execution
from ai_coding_harness.db.models import ExecutionEvent, ExecutionRun
from ai_coding_harness.safety.redact import redact

logger = logging.getLogger(__name__)
AUDIT_RUN_METADATA_KEY = "execution_audit_run_id"
parent_call: ContextVar[str | None] = ContextVar("audit_parent_call", default=None)
_BATCH_SIZE = 32
_QUEUE_SIZE = 256
_SENSITIVE_KEYS = {
    "authorization",
    "api_key",
    "access_token",
    "refresh_token",
    "token",
    "password",
    "secret",
    "cookie",
    "private_key",
}


def sanitize(value: Any, terms: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {
            redact(str(key), terms): (
                "[redacted]"
                if str(key).lower().replace("-", "_") in _SENSITIVE_KEYS
                else sanitize(item, terms)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(item, terms) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value), terms)


class ExecutionRecorder:
    """A turn-scoped producer with one batched database writer."""

    def __init__(
        self,
        database: Database,
        *,
        session_id: int,
        thread_id: str,
        project: str,
        intent: str,
        terms: tuple[str, ...],
        task_id: int | None,
        run_id: str | None = None,
    ) -> None:
        self.run_id = run_id or str(uuid4())
        self.terms = terms
        self._database = database
        self._session_id = session_id
        self._thread_id = thread_id
        self._project = project
        self._intent = intent
        self._task_id = task_id
        self._resume = run_id is not None
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(_QUEUE_SIZE)
        self._writer: asyncio.Task[None] | None = None
        self._dropped = 0

    async def start(self) -> None:
        try:
            async with self._database.session() as db:
                row = await db.get(ExecutionRun, self.run_id) if self._resume else None
                if row is None:
                    db.add(
                        ExecutionRun(
                            id=self.run_id,
                            session_id=self._session_id,
                            thread_id=self._thread_id,
                            project=self._project,
                            intent=self._intent,
                            task_id=self._task_id,
                            status="running",
                            started_at=datetime.now(UTC),
                        )
                    )
                elif (row.session_id, row.thread_id) == (self._session_id, self._thread_id):
                    row.status = "running"
                    row.finished_at = None
                    row.summary = None
                    self._dropped = row.dropped_events
                else:
                    return
        except Exception:
            logger.warning("Could not start execution audit run %s", self.run_id, exc_info=True)
            return
        self._writer = asyncio.create_task(self._write(), name=f"execution-audit-{self.run_id}")

    async def start_tool(
        self,
        *,
        actor: str,
        name: str,
        call_id: str | None,
        detail: dict[str, Any],
        full: dict[str, Any] | None,
    ) -> int | None:
        if self._writer is None:
            return None
        try:
            row = ExecutionEvent(
                run_id=self.run_id,
                occurred_at=datetime.now(UTC),
                actor=actor[:64],
                kind="tool",
                name=name[:255],
                status="running",
                call_id=call_id[:255] if call_id else None,
                parent_call_id=(parent_call.get() or "")[:255] or None,
                detail=sanitize(detail, self.terms),
                full_content=self._encode_full(full),
            )
            async with self._database.session() as db:
                db.add(row)
                await db.flush()
                event_id = row.id
            return event_id
        except Exception:
            self._dropped += 1
            logger.warning("Could not start tool audit event %s", self.run_id, exc_info=True)
            return None

    async def finish_tool(
        self,
        event_id: int | None,
        *,
        status: str,
        detail: dict[str, Any],
        full: dict[str, Any] | None,
        duration_ms: int,
    ) -> None:
        if event_id is None:
            return
        try:
            values = {
                "status": status,
                "detail": sanitize(detail, self.terms),
                "duration_ms": duration_ms,
            }
            if full is not None:
                values["full_content"] = self._encode_full(full)
            async with self._database.session() as db:
                await db.execute(
                    update(ExecutionEvent)
                    .where(
                        ExecutionEvent.id == event_id,
                        ExecutionEvent.run_id == self.run_id,
                        ExecutionEvent.status == "running",
                    )
                    .values(**values)
                )
        except Exception:
            self._dropped += 1
            logger.warning("Could not finalize tool audit event %s", event_id, exc_info=True)

    def _encode_full(self, full: dict[str, Any] | None) -> str | None:
        return (
            json.dumps(sanitize(full, self.terms), ensure_ascii=False) if full is not None else None
        )

    def record(
        self,
        *,
        actor: str,
        kind: str,
        name: str,
        status: str,
        detail: dict[str, Any] | None = None,
        full: dict[str, Any] | None = None,
        call_id: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        if self._writer is None:
            return
        if self._queue.full():
            self._dropped += 1
            return
        try:
            payload = {
                "run_id": self.run_id,
                "occurred_at": datetime.now(UTC),
                "actor": actor[:64],
                "kind": kind,
                "name": name[:255],
                "status": status,
                "call_id": call_id[:255] if call_id else None,
                "parent_call_id": (parent_call.get() or "")[:255] or None,
                "duration_ms": duration_ms,
                "detail": sanitize(detail or {}, self.terms),
                "full_content": self._encode_full(full),
            }
            self._queue.put_nowait(payload)
        except Exception:
            self._dropped += 1
            logger.warning("Could not encode execution audit event %s", self.run_id, exc_info=True)

    async def _write(self) -> None:
        while True:
            first = await self._queue.get()
            if first is None:
                return
            batch = [first]
            done = False
            # Allow a short burst of parallel tool calls to share a transaction.
            while len(batch) < _BATCH_SIZE:
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item is None:
                    done = True
                    break
                batch.append(item)
            try:
                async with self._database.session() as db:
                    await db.execute(insert(ExecutionEvent), batch)
            except Exception:
                self._dropped += len(batch)
                logger.warning(
                    "Could not persist execution audit batch %s", self.run_id, exc_info=True
                )
            if done:
                return

    async def finish(self, status: str, detail: dict[str, Any], *, task_id: int | None) -> None:
        writer, self._writer = self._writer, None
        if writer is None:
            return
        await self._queue.put(None)
        await writer
        try:
            async with self._database.session() as db:
                row = await db.get(ExecutionRun, self.run_id)
                if row is not None:
                    row.status = status
                    row.finished_at = datetime.now(UTC)
                    row.stop_detail = sanitize(detail, self.terms)
                    row.dropped_events = self._dropped
                    row.summary = await summarize_execution(db, self.run_id)
                    if task_id is not None:
                        row.task_id = task_id
        except Exception:
            logger.warning("Could not finalize execution audit run %s", self.run_id, exc_info=True)


def current_recorder() -> ExecutionRecorder | None:
    # Read the same turn state shared by the graph and its delegated tools.
    from ai_coding_harness.tools.context import get_configurable

    return getattr(get_configurable("turn_state"), "execution_audit", None)
