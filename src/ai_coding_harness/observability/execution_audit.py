"""Best-effort execution audit persistence."""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

from ai_coding_harness.db import Database
from ai_coding_harness.db.execution_summary import summarize_execution
from ai_coding_harness.db.models import ExecutionEvent, ExecutionRun
from ai_coding_harness.safety.redact import redact

logger = logging.getLogger(__name__)
AUDIT_RUN_METADATA_KEY = "execution_audit_run_id"
parent_call: ContextVar[str | None] = ContextVar("audit_parent_call", default=None)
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
    """Persist audit events for one execution."""

    def __init__(
        self,
        database: Database,
        *,
        execution_id: str,
        logical_run_id: str,
        terms: tuple[str, ...],
    ) -> None:
        self.execution_id = execution_id
        self.logical_run_id = logical_run_id
        self.terms = terms
        self._database = database
        self._dropped = 0

    async def finish_record(
        self,
        event_id: int | None,
        *,
        status: str,
        duration_ms: int,
        detail: dict[str, Any] | None = None,
        full: dict[str, Any] | None = None,
    ) -> None:
        if event_id is None:
            return
        try:
            values = {
                "status": status,
                "detail": sanitize(detail or {}, self.terms),
                "duration_ms": duration_ms,
            }
            if full is not None:
                values["full_content"] = self._encode_full(full)
            async with self._database.session() as db:
                await db.execute(
                    update(ExecutionEvent)
                    .where(
                        ExecutionEvent.id == event_id,
                        ExecutionEvent.execution_id == self.execution_id,
                        ExecutionEvent.status == "running",
                    )
                    .values(**values)
                )
        except Exception:
            self._dropped += 1
            logger.warning("Could not finalize tool audit event %s", event_id, exc_info=True)

    async def start_record(
        self,
        *,
        actor: str,
        kind: str,
        name: str,
        status: str,
        call_id: str | None = None,
        detail: dict[str, Any] | None = None,
        full: dict[str, Any] | None = None,
    ) -> int | None:
        try:
            row = ExecutionEvent(
                execution_id=self.execution_id,
                occurred_at=datetime.now(UTC),
                actor=actor[:64],
                kind=kind,
                name=name[:255],
                status=status,
                call_id=call_id[:255] if call_id else None,
                parent_call_id=(parent_call.get() or "")[:255] or None,
                detail=sanitize(detail or {}, self.terms),
                full_content=self._encode_full(full),
            )
            async with self._database.session() as db:
                db.add(row)
                await db.flush()
                event_id = row.id
            return event_id
        except Exception:
            self._dropped += 1
            logger.warning("Could not start tool audit event %s", self.execution_id, exc_info=True)
            return None

    def _encode_full(self, full: dict[str, Any] | None) -> str | None:
        return (
            json.dumps(sanitize(full, self.terms), ensure_ascii=False) if full is not None else None
        )

    async def finish(self) -> None:
        try:
            async with self._database.session() as db:
                row = await db.get(ExecutionRun, self.execution_id)
                if row is not None:
                    row.dropped_events = self._dropped
                    executions = select(ExecutionRun.id).where(ExecutionRun.id == self.execution_id)
                    row.summary = await summarize_execution(db, executions)
        except Exception:
            logger.warning("Could not finalize execution audit run %s", self.execution_id, exc_info=True)


def current_recorder() -> ExecutionRecorder | None:
    from ai_coding_harness.agent.turn_context import current_turn

    turn = current_turn()
    return turn.execution_audit if turn else None
