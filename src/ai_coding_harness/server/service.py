"""Facade for starting, resuming and inspecting chat turns.

API 路由只做 HTTP 转换，业务逻辑集中在这一层。
"""

from collections.abc import AsyncIterator
from typing import Any

from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.infra import repo_cache
from ai_coding_harness.server.intent import IntentDecider, detect_intent
from ai_coding_harness.session.manager import Session, SessionManager

from .turn import changes as turn_changes
from .turn import intent as turn_intent
from .turn import records as turn_records
from .turn import usage as turn_usage
from .turn.approvals import ApprovalFlow, ApprovalStore
from .turn.changes import TurnChanges
from .turn.chat import ChatTurn
from .turn.clarify import TurnClarifications
from .turn.common import (
    _CHANGES_MAX_FILES,
    _PLAN_TOOLS,
    _REFUSAL_HINT,
    _REFUSAL_HINTS,
    _TITLE_MAX,
    _USAGE_FRAME_MIN_GAP,
    CANCELLED_BY_USER,
    INTERRUPTED_EMPTY,
    INTERRUPTED_PARTIAL,
    WORKSPACE_ERROR_MESSAGE,
    _main_model,
    _main_window,
    _pr_refs,
    _ratio,
    _redacted_parts,
    _redacted_todos,
    _title_from,
    credential_refusal,
    plan_payload,
)
from .turn.intent import TurnIntent
from .turn.records import TurnRecords
from .turn.runner import TurnExecutor
from .turn.usage import TurnUsage


class HarnessService:
    """Stable API for RunHub and HTTP, with explicit workflow composition."""

    def __init__(
        self,
        *,
        settings: Settings,
        manager: SessionManager,
        database: Database,
        intent_jev: IntentDecider | None = None,
    ) -> None:
        self._manager = manager
        self._intents = TurnIntent(settings=settings, database=database, intent_jev=intent_jev)
        self._clarifications = TurnClarifications(database=database)
        self._approval_store = ApprovalStore(settings=settings, database=database, manager=manager)
        records = TurnRecords(database=database)
        self._records = records
        self._executor = TurnExecutor(
            settings=settings,
            manager=manager,
            approvals=self._approval_store,
            changes=TurnChanges(settings=settings, manager=manager),
            clarifications=self._clarifications,
            records=records,
            usage=TurnUsage(settings=settings),
            database=database,
        )
        self._chat_turn = ChatTurn(
            settings=settings,
            database=database,
            manager=manager,
            intents=self._intents,
            clarifications=self._clarifications,
            records=records,
            executor=self._executor,
        )
        self._approval_flow = ApprovalFlow(
            settings=settings,
            database=database,
            manager=manager,
            approvals=self._approval_store,
            intents=self._intents,
            records=records,
            executor=self._executor,
        )

    def chat(
        self,
        session: Session,
        message: str,
        *,
        clarification_id: str | None = None,
        choice: int | str | None = None,
        answers: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        return self._chat_turn.chat(
            session,
            message,
            clarification_id=clarification_id,
            choice=choice,
            answers=answers,
        )

    def resume_git_approval(
        self,
        session: Session,
        approval_id: str,
        choice: str,
    ) -> AsyncIterator[dict[str, Any]]:
        return self._approval_flow.resume(session, approval_id, choice)

    async def pending_git_approval(self, session: Session) -> dict[str, Any] | None:
        return await self._approval_store.pending(session)

    async def is_output_interrupted(self, session: Session, run_id: str) -> bool:
        return await self._records.is_output_interrupted(session, run_id)

    async def pending_clarification(self, session: Session) -> dict[str, Any] | None:
        return await self._clarifications.pending_clarification(session)

    async def aclose(self) -> None:
        await self._intents.aclose()

    async def invalidate_model_cache(self, user_id: int) -> None:
        await self._intents.invalidate_model_cache(user_id)

    async def capture_restart_recovery(self, session: Any) -> str | None:
        """Save the active workspace before graceful shutdown."""
        return await self._manager.capture_restart_recovery(session)


__all__ = [
    "CANCELLED_BY_USER",
    "INTERRUPTED_EMPTY",
    "INTERRUPTED_PARTIAL",
    "WORKSPACE_ERROR_MESSAGE",
    "_CHANGES_MAX_FILES",
    "_PLAN_TOOLS",
    "_REFUSAL_HINT",
    "_REFUSAL_HINTS",
    "_TITLE_MAX",
    "_USAGE_FRAME_MIN_GAP",
    "HarnessService",
    "_main_model",
    "_main_window",
    "_pr_refs",
    "_ratio",
    "_redacted_parts",
    "_redacted_todos",
    "_title_from",
    "credential_refusal",
    "dao",
    "detect_intent",
    "plan_payload",
    "repo_cache",
    "turn_changes",
    "turn_intent",
    "turn_records",
    "turn_usage",
]
