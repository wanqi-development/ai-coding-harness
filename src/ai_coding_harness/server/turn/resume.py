"""Restore an interrupted turn and delegate graph execution."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from ai_coding_harness.agent.middleware.skill_sync import SkillSyncMiddleware
from ai_coding_harness.agent.profiles import TASK_TYPES, profile_for
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.db.models import TurnInterrupt
from ai_coding_harness.safety.credential_pii import (
    credential_detector,
    credential_terms,
    redact_credentials,
)
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.session.manager import Session, SessionManager, WorkspaceError
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace

from .approvals import ApprovalStore
from .binding_service import WorkspaceBindingService
from .common import WORKSPACE_ERROR_MESSAGE
from .continuation import TurnContinuation
from .records import TurnRecords

if TYPE_CHECKING:
    from .runner import TurnExecutor


logger = logging.getLogger(__name__)


class ResumeTurn:
    """Validate a paused checkpoint and pass its restored state to the executor."""

    def __init__(
        self,
        *,
        settings: Settings,
        database: Database,
        manager: SessionManager,
        approvals: ApprovalStore,
        records: TurnRecords,
        executor: TurnExecutor,
    ) -> None:
        self._settings = settings
        self._db = database
        self._manager = manager
        self._approvals = approvals
        self._records = records
        self._executor = executor

    async def _restore_workspace(
        self, session: Session, runtime: SandboxRuntime, execution: dict[str, Any],
    ) -> tuple[Session, SandboxRuntime | Workspace]:
        return await WorkspaceBindingService(
            manager=self._manager, database=self._db, records=self._records,
        ).restore(session, runtime, execution)

    async def resume(
        self, session: Session, approval_id: str, choice: str
    ) -> AsyncIterator[dict[str, Any]]:
        async with self._db.session() as db:
            row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id)
        if row is None:
            yield {"type": "error", "error": "中断不存在。"}
            yield {"type": "done"}
            return
        if not interrupts.matches_resume(row, choice):
            yield {"type": "error", "error": "中断未提交或恢复请求与已提交结果不匹配。"}
            yield {"type": "done"}
            return
        failed = False
        try:
            with interrupts.resume_context(row):
                async for event in self._resume_graph(session, approval_id, choice, row):
                    failed |= event["type"] == "error"
                    yield event
        except (Exception, asyncio.CancelledError):
            failed = True
            raise
        finally:
            # Preparation can fail before begin_resume claims the response.
            # Persist a terminal outcome so refresh cannot reopen a dead request.
            if failed:
                await self._approvals.finish_resume(session, approval_id, failed=True)

    async def _resume_graph(
        self,
        session: Session,
        approval_id: str,
        choice: str,
        row: TurnInterrupt,
    ) -> AsyncIterator[dict[str, Any]]:
        turn = row.continuation
        interrupt_id = row.graph_interrupt_id
        thread_id = self._manager.thread_id(session)
        if (
            not isinstance(turn, dict)
            or not turn
            or not interrupt_id
            or row.completed_at
            or row.thread_id != thread_id
        ):
            yield {"type": "error", "error": "审批已失效或对应的轮次不存在。"}
            yield {"type": "done"}
            return
        intent = turn.get("intent")
        message = turn.get("message")
        if intent not in TASK_TYPES or not isinstance(message, str):
            yield {"type": "error", "error": "审批缺少恢复所需的轮次信息。"}
            yield {"type": "done"}
            return
        try:
            runtime = await self._manager.ensure_runtime(session)
        except WorkspaceError:
            yield {"type": "error", "error": WORKSPACE_ERROR_MESSAGE}
            yield {"type": "done"}
            return
        base_workspace = (session, runtime)
        continuation = TurnContinuation.from_details(turn)
        try:
            execution = continuation.workspace_checkpoint()
            continuation.repository_states(session)
            opened_id = continuation.state.get("opened_task_id")
            opened = None
            if opened_id is not None:
                if (type(opened_id) is not int or opened_id <= 0
                        or execution.get("task_id") not in (None, opened_id)):
                    raise ValueError("审批对应任务编号不一致。")
                opened = await WorkspaceBindingService(
                    manager=self._manager, database=self._db, records=self._records,
                ).snapshot(session, opened_id)
            restored = await self._restore_workspace(session, runtime, execution)
            if not opened and execution and "repository_id" not in execution:
                session, runtime = restored
        except ValueError as exc:
            logger.warning("workspace_restore_failed session_id=%s", session.db_id)
            yield {"type": "error", "error": str(exc)}
            yield {"type": "done"}
            return
        profile = profile_for(intent)
        agent = self._manager.get_agent(runtime, session, profile)
        snapshot = await agent.aget_state({"configurable": {"thread_id": thread_id}})
        if not any(
            item.id == interrupt_id
            and isinstance(item.value, dict)
            and item.value.get("approval_id") == approval_id
            for item in snapshot.interrupts
        ):
            await self._approvals.finish_resume(session, approval_id, failed=True)
            yield {"type": "error", "error": "审批对应的中断已结束。"}
            yield {"type": "done"}
            return
        if not isinstance(message, str):
            message = next(
                (
                    item.text
                    for item in reversed(snapshot.values.get("messages", ()))
                    if isinstance(item, HumanMessage)
                ),
                None,
            )
            if message is None:
                yield {"type": "error", "error": "审批对应的检查点缺少原始用户消息。"}
                yield {"type": "done"}
                return
        resume_payload = await self._approvals.begin_resume(session, approval_id, choice)
        if resume_payload is None:
            yield {"type": "error", "error": "中断已结束或无法恢复。"}
            yield {"type": "done"}
            return

        get_settings = getattr(self._manager, "settings_for", None)
        settings = get_settings(session) if get_settings is not None else self._settings
        terms = credential_terms(settings, session.repo)
        detector = credential_detector(terms)
        message = redact_credentials(message, detector)
        context = continuation.restore_context(session, runtime, message=message)
        context.base_workspace = base_workspace
        if opened:
            context.opened_task = opened
        if execution and (opened or "repository_id" in execution):
            key = execution["task_id"], execution["session_repo_id"]
            context.resources[key] = restored
            if execution.get("source_sha"):
                context.resumed_source = key, execution["source_sha"]
        context.request.dialogue = [
            {**item, "content": redact_credentials(item["content"], detector)}
            for item in context.request.dialogue
        ]
        paused = failed = False
        try:
            # Resume starts at the interrupted node and may skip abefore_agent.
            await SkillSyncMiddleware(self._db, settings.sandbox_skills_dir).ensure_synced(context, resume=True)
            async for event in self._executor.execute(
                context, intent, terms,
                clarification=turn.get("clarification"),
                continuation=continuation,
                agent=agent,
                graph_input=Command(resume={interrupt_id: resume_payload}),
            ):
                paused |= event["type"] == "approval"
                failed |= event["type"] == "error"
                yield event
        except Exception:
            await self._approvals.finish_resume(session, approval_id, failed=True)
            raise
        await self._approvals.finish_resume(session, approval_id, failed=failed)
        if paused:
            return
        yield {"type": "done"}
