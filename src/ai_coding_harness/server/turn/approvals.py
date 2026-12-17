"""Persist interrupt checkpoints and adapt them to the approval UI."""

from typing import Any

from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.db.models import AgentSession
from ai_coding_harness.safety.redact import secret_terms
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.session.manager import Session, SessionManager

from .collector import redact_run_payload


class ApprovalStore:
    """Read and persist approval links without depending on execution."""

    def __init__(self, *, settings: Settings, database: Database, manager: SessionManager) -> None:
        self._settings = settings
        self._db = database
        self._manager = manager

    async def bind_interrupt(
        self,
        session: Session,
        approval_id: str,
        interrupt_id: str,
        **continuation: Any,
    ) -> dict[str, Any]:
        async with self._db.session() as db:
            row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id, lock=True)
            if row is None:
                raise RuntimeError("Interrupt disappeared before checkpointing")
            await interrupts.bind_pause(
                db, row=row, graph_interrupt_id=interrupt_id,
                thread_id=self._manager.thread_id(session), continuation=continuation,
            )
            return interrupts.public_payload(row)

    async def pending(self, session: Session) -> dict[str, Any] | None:
        async with self._db.session() as db:
            row = await interrupts.pending_request(db, session_id=session.db_id)
            if row is None or not row.graph_interrupt_id:
                return None
            payload = interrupts.public_payload(row)
        terms = secret_terms(
            session.repo.token if session.repo else None,
            *self._settings.code_platform_secret_values(),
            *self._settings.model_secret_values(),
        )
        return redact_run_payload(payload, terms)

    async def begin_resume(self, session: Session, approval_id: str, choice: str) -> dict | None:
        try:
            async with self._db.session() as db:
                row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id, lock=True)
                return await interrupts.begin_resume(db, row=row, choice=choice) if row is not None else None
        except ValueError:
            return None

    async def finish_resume(self, session: Session, approval_id: str, *, failed: bool = False) -> None:
        async with self._db.session() as db:
            row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id, lock=True)
            if row is not None:
                await interrupts.finish_request(db, row=row, failed=failed)

    async def fail_execution(self, session_id: str, interrupt_id: str, execution_id: str) -> None:
        """Finalize an execution which could not even prepare its Session."""
        async with self._db.session() as db:
            owner_id = await db.scalar(select(AgentSession.id).where(AgentSession.public_id == session_id))
            if owner_id is None:
                return
            row = await interrupts.get_request(db, session_id=owner_id, interrupt_id=interrupt_id, lock=True)
            if row is not None and row.resume_execution_id == execution_id:
                await interrupts.finish_request(db, row=row, failed=True)
