"""Application service for resolving and binding a model-selected work target."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ai_coding_harness.agent.target_scope import BindingError, select_target
from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.db import Database
from ai_coding_harness.session.manager import SessionManager

from .records import TurnRecords
from .task_target import WorkTarget, bind_work_target


@dataclass(frozen=True, slots=True)
class WorkspaceBindingResult:
    session: Any
    runtime: Any
    payload: dict[str, Any]


class WorkspaceBindingService:
    """Keep target selection, workspace preparation and turn publication together."""

    def __init__(
        self,
        *,
        manager: SessionManager,
        database: Database | None,
        records: TurnRecords,
        bind_fn: Callable[..., Awaitable[tuple[Any, Any]]] = bind_work_target,
    ) -> None:
        self._manager = manager
        self._database = database
        self._records = records
        self._bind_fn = bind_fn

    async def bind(self, context: TurnContext, target: WorkTarget, *, terms: tuple[str, ...] = ()) -> WorkspaceBindingResult:
        if context.plan.awaiting_confirmation_id is not None and target.operation in {"execute", "resume"}:
            raise BindingError(
                "PLAN_AWAITING_CONFIRMATION",
                f"方案 #{context.plan.awaiting_confirmation_id} 等待用户确认，本轮不能开始实施。",
            )
        await select_target(
            self._database,
            context.session,
            context.target_scope,
            task_id=target.task_id,
            plan_id=target.plan_id,
            pr_number=target.pr_number,
            session_repo_id=target.session_repo_id,
            operation=target.operation,
            review_id=target.review_id,
        )
        if target.task_id is None and context.target_scope.task_id is not None:
            target = target.model_copy(update={
                "task_id": context.target_scope.task_id,
                "plan_id": None,
                "pr_number": None,
                "relation": "same",
            })
        if target.operation == "repair" and target.review_id is None and context.target_scope.review_id is not None:
            target = target.model_copy(update={"review_id": context.target_scope.review_id})
        session, runtime = await self._bind_fn(
            self._manager,
            self._database,
            self._records,
            context.session,
            context.runtime,
            target,
            scope=context.target_scope,
        )
        context.target_scope.failure = None
        context.bind_workspace(session, runtime)
        if runtime.task.pull_request_id is not None:
            context.pr.refs = {"head": runtime.task.branch, "base": runtime.task.base_ref}
        if runtime.task.plan_id is not None:
            context.plan.bind(runtime.task.plan_id, delivery_only=runtime.task.plan_read_only)
        payload = {
            **(runtime.task_payload() or {}),
            "worktree": runtime.task.repo_dir,
            "session_repo_id": runtime.task.session_repo_id,
            "action": target.action or target.operation,
        }
        return WorkspaceBindingResult(session=session, runtime=runtime, payload=payload)
