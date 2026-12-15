"""Persist and resume Git approvals for checkpointed turns."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from ai_coding_harness.agent.profiles import TASK_TYPES, profile_for
from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import git_approvals
from ai_coding_harness.db.models import GitApproval
from ai_coding_harness.safety.credential_pii import credential_detector, credential_terms, redact_credentials
from ai_coding_harness.safety.redact import redact, secret_terms
from ai_coding_harness.server.output_run_context import current_output_run
from ai_coding_harness.session.manager import Session, SessionManager, WorkspaceError
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace, default_repo_dir
from ai_coding_harness.tools.review import cleanup_pr_review_snapshots

from .collector import redact_run_payload
from .common import WORKSPACE_ERROR_MESSAGE
from .continuation import TurnContinuation
from .records import TurnRecords
from .task_target import WorkTarget, bind_work_target

if TYPE_CHECKING:
    from .runner import TurnExecutor


class ApprovalStore:
    """Read and persist approval links without depending on execution."""

    def __init__(self, *, settings: Settings, database: Database, manager: SessionManager) -> None:
        self._settings = settings
        self._db = database
        self._manager = manager

    async def _approval_payload(self, db, row: GitApproval) -> dict[str, Any]:
        payload = dao.approval_payload(row)
        if plan_id := git_approvals.paused_git_plan_id(row):
            plan = await dao.get_plan(db, session_id=row.session_id, plan_id=plan_id)
            if plan is not None and plan.status == "executing":
                payload["options"] = [
                    *payload["options"],
                    {
                        "id": git_approvals.REQUEST_PLAN_CLOSE,
                        "label": f"放弃方案 #{plan_id}…",
                        "description": "进入方案关闭确认。",
                        "tone": "neutral",
                    },
                ]
        return payload

    async def bind_interrupt(
        self,
        session: Session,
        approval_id: str,
        interrupt_id: str,
        *,
        thread_id: str | None = None,
        **continuation: Any,
    ) -> dict[str, Any]:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            if row is None:
                raise RuntimeError("Git approval disappeared before checkpointing")
            row.details = {
                **row.details,
                "_turn": {**(row.details.get("_turn") or {}), **continuation},
                "_interrupt_id": interrupt_id,
                "_resume_thread": thread_id or self._manager.thread_id(session),
            }
            await db.flush()
            return await self._approval_payload(db, row)

    async def pending(self, session: Session) -> dict[str, Any] | None:
        async with self._db.session() as db:
            row = await dao.resumable_approval(db, session_id=session.db_id)
            if row is None or not row.details.get("_interrupt_id"):
                return None
            payload = await self._approval_payload(db, row)
            if row.action == git_approvals.COMMAND_ENV_ACTION and (run_id := row.details.get("_credential_run_id")):
                payload["run_id"] = run_id
        terms = secret_terms(
            session.repo.token if session.repo else None,
            *self._settings.code_platform_secret_values(),
            *self._settings.model_secret_values(),
        )
        return redact_run_payload(payload, terms)

    async def finish_resume(self, session: Session, approval_id: str) -> None:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            if row is not None:
                row.details = {**row.details, "_resume_finished": "yes"}


class ApprovalFlow:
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
        self, session: Session, runtime: SandboxRuntime, execution: dict[str, Any], *, state: TurnState | None = None,
    ) -> tuple[Session, SandboxRuntime | Workspace]:
        """Only reopen the saved target. Never choose another task or confirm a plan."""
        if not execution:
            return session, runtime
        plan_id = execution.get("plan_id")
        binding_id = execution.get("session_repo_id")
        pr_number = execution.get("pr_number")
        task_id = execution.get("task_id")
        ids = (plan_id, binding_id, pr_number, task_id, execution.get("session_id"), execution.get("pull_request_id"))
        kind = "PR " if pr_number is not None else "方案" if plan_id is not None else "仓库"
        try:
            if execution.get("session_id", session.db_id) != session.db_id:
                raise ValueError("invalid approval session")
            if binding_id is None and (task_id is None or "session_repo_id" in execution):
                raise ValueError("missing approval repository")
            if task_id is None and execution.get("pull_request_id") is not None:
                raise ValueError("missing approval task")
            if any(type(value) is not int or value <= 0 for value in ids if value is not None):
                raise ValueError("invalid approval target")
            if (plan_id is not None or pr_number is not None) and (binding_id is None or task_id is None):
                raise ValueError("incomplete approval target")
            target = WorkTarget(
                task_id=task_id, session_repo_id=binding_id, requirement="",
                operation=execution.get("operation") or "resume",
            ).model_copy(update={"plan_id": plan_id, "pr_number": pr_number})
            return await bind_work_target(
                self._manager, self._db, self._records, session, runtime,
                state if state is not None else TurnState(), target, saved=execution,
            )
        except ValueError as exc:
            raise ValueError(f"无法核对审批对应的{kind}工作区，未执行 Git 操作。") from exc

    async def resume(
        self, session: Session, approval_id: str, choice: str
    ) -> AsyncIterator[dict[str, Any]]:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            details = dict(row.details) if row is not None else {}
            action = row.action if row is not None else None
            git_plan_id = git_approvals.paused_git_plan_id(row) if row is not None else None
            plan_id = details.get("plan_id") if action == git_approvals.PLAN_DELETE_ACTION else None
        if choice == git_approvals.REQUEST_PLAN_CLOSE:
            if git_plan_id is None:
                yield {"type": "error", "error": "这条审批已失效，或没有对应的执行方案。"}
                yield {"type": "done"}
            else:
                async for event in self._run_paused_plan_close(session, git_plan_id, approval_id):
                    yield event
            return
        if (
            plan_id is not None
            and (git_id := details.get("_git_approval_id"))
            and not details.get("_resume_finished")
        ):
            async for event in self._run_paused_plan_close(
                session,
                plan_id,
                git_id,
                confirmation=(approval_id, choice, details),
            ):
                yield event
            return
        turn = details.get("_turn")
        interrupt_id = details.get("_interrupt_id")
        thread_id = self._manager.thread_id(session)
        if (
            not isinstance(turn, dict)
            or not turn
            or not interrupt_id
            or details.get("_resume_finished")
            or details.get("_resume_thread", details.get("thread_id")) != thread_id
        ):
            yield {"type": "error", "error": "审批已失效或对应的轮次不存在。"}
            yield {"type": "done"}
            return
        intent = turn.get("intent")
        message = turn.get("message")
        # Older Skill approvals persisted the graph snapshot without the original turn input.
        legacy_skill_publish = action == git_approvals.SKILL_PUBLISH_ACTION
        if legacy_skill_publish and intent is None:
            intent = "skill-manager"
        if intent not in TASK_TYPES or (not isinstance(message, str) and not legacy_skill_publish):
            yield {"type": "error", "error": "审批缺少恢复所需的轮次信息。"}
            yield {"type": "done"}
            return
        try:
            runtime = await self._manager.ensure_runtime(session)
        except WorkspaceError:
            yield {"type": "error", "error": WORKSPACE_ERROR_MESSAGE}
            yield {"type": "done"}
            return
        continuation = TurnContinuation.from_details(turn)
        try:
            execution = continuation.workspace_checkpoint()
            state = continuation.restore_state(message=message or "", settings=self._settings)
            session, runtime = await self._restore_workspace(session, runtime, execution, state=state)
        except ValueError as exc:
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
            await self._approvals.finish_resume(session, approval_id)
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
        async with self._db.session() as db:
            row = await dao.resolve_approval(
                db, session_id=session.db_id, approval_id=approval_id, choice=choice,
                **({"run_id": current_output_run.get()} if action == git_approvals.COMMAND_ENV_ACTION else {}),
            )
            expired = row is not None and row.status == "expired"
            decision = row.choice if row is not None and not expired else None

        resume_payload = {"approval_id": approval_id, "choice": decision}
        if action == git_approvals.COMMAND_ENV_ACTION and decision == f"provide:{approval_id}":
            resume_payload = {"approval_id": approval_id, "choice": "provide", "credential_ref": approval_id}

        if action == git_approvals.COMMAND_ENV_ACTION and expired:
            resume_payload["choice"] = "expired"

        get_settings = getattr(self._manager, "settings_for", None)
        settings = get_settings(session) if get_settings is not None else self._settings
        terms = credential_terms(settings, session.repo)
        detector = credential_detector(terms)
        message = redact_credentials(message, detector)
        state.message = message
        state.intent_context.dialogue = [
            {**item, "content": redact_credentials(item["content"], detector)}
            for item in state.intent_context.dialogue
        ]
        if not isinstance(runtime, Workspace):
            state.validation_backend = runtime.backend
            state.validation_repo_dir = default_repo_dir(self._settings, session)
        paused = False
        try:
            async for event in self._executor.execute(
                session,
                runtime,
                message,
                intent,
                terms,
                state=state,
                clarification=turn.get("clarification"),
                initial_pr_refs=continuation.pr_refs,
                continuation=continuation,
                agent=agent,
                resume=Command(
                    resume={interrupt_id: resume_payload}
                ),
            ):
                paused |= event["type"] == "approval"
                yield event
            await self._approvals.finish_resume(session, approval_id)
            if paused:
                return
        finally:
            if not paused and state.review_snapshot_dirs:
                await cleanup_pr_review_snapshots(state.validation_backend, state)
        yield {"type": "done"}

    async def _run_paused_plan_close(
        self,
        session: Session,
        plan_id: int,
        git_id: str,
        *,
        confirmation: tuple[str, str, dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        # Keep the original Git checkpoint intact until deletePlan commits.
        thread_id = f"{self._manager.thread_id(session)}:plan-close:{git_id}"
        state = TurnState()
        config = {
            "configurable": {
                "thread_id": thread_id,
                "turn_state": state,
                "allow_stopped_plan_close": True,
                "plan_close_git_approval": git_id,
            }
        }
        graph = self._manager.plan_close_graph(session)
        if confirmation is None:
            async with self._db.session() as db:
                plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None or plan.status != "executing":
                yield {"type": "error", "error": "待关闭的方案状态已变化。"}
                if pending := await self._approvals.pending(session):
                    yield {"type": "approval", "approval": pending}
                yield {"type": "done"}
                return
            # A fresh tool ID allows retry after a previous denial.
            graph_input = {
                "messages": [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": str(uuid4()),
                                "name": git_approvals.PLAN_DELETE_ACTION,
                                "args": {"plan_id": plan_id},
                                "type": "tool_call",
                            }
                        ],
                    )
                ]
            }
        else:
            approval_id, choice, details = confirmation
            interrupt_id = details.get("_interrupt_id")
            snapshot = await graph.aget_state(config)
            if details.get("_resume_thread") != thread_id or not any(
                item.id == interrupt_id and item.value.get("approval_id") == approval_id
                for item in snapshot.interrupts
            ):
                await self._approvals.finish_resume(session, approval_id)
                yield {"type": "error", "error": "方案关闭确认已失效。"}
                yield {"type": "done"}
                return
            async with self._db.session() as db:
                row = await dao.resolve_approval(
                    db, session_id=session.db_id, approval_id=approval_id, choice=choice
                )
                expired = row is not None and row.status == "expired"
            decision = row.choice if row is not None and not expired else None
            graph_input = Command(
                resume={interrupt_id: {"approval_id": approval_id, "choice": decision}}
            )

        result = await graph.ainvoke(graph_input, config)
        snapshot = await graph.aget_state(config)
        if snapshot.interrupts:
            for item in snapshot.interrupts:
                await self._approvals.bind_interrupt(
                    session,
                    item.value["approval_id"],
                    item.id,
                    thread_id=thread_id,
                )
            yield {"type": "approval", "approval": await self._approvals.pending(session)}
            yield {"type": "done", "paused": True}
            return

        if confirmation is not None:
            await self._approvals.finish_resume(session, confirmation[0])
        terms = secret_terms(
            session.repo.token if session.repo else None,
            *self._settings.code_platform_secret_values(),
            *self._settings.model_secret_values(),
        )
        reply = redact(result["messages"][-1].text, terms)
        await self._records.record(session, type="assistant", summary=reply[:200], content=reply)
        yield {"type": "ai", "content": reply}
        for closed_plan_id in state.closed_plan_ids:
            yield {"type": "plan_closed", "plan_id": closed_plan_id}
        if pending := await self._approvals.pending(session):
            yield {"type": "approval", "approval": pending}
        yield {"type": "done"}
