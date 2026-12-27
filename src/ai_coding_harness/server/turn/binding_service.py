"""Application service for resolving and binding a model-selected work target."""

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.db import Database
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace

from .records import TurnRecords
from .task_target import WorkTarget, bind_work_target
from .work_task_service import open_task

logger = logging.getLogger(__name__)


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

    async def restore(
        self, session: Session, runtime: SandboxRuntime, execution: dict[str, Any],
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
                task_id=task_id, session_repo_id=binding_id,
                operation=execution.get("operation") or "resume",
                review_id=execution.get("review_id"),
            ).model_copy(update={"plan_id": plan_id, "pr_number": pr_number})
            scoped, workspace = await self._bind_fn(
                self._manager, self._database, self._records, session, runtime,
                target, saved=execution,
            )
            actual = workspace.task.checkpoint()
            if any(actual[key] != execution[key] for key in actual.keys() & execution.keys()):
                raise ValueError("审批工作区身份已变化")
            return scoped, workspace
        except ValueError as exc:
            raise ValueError(f"无法核对审批对应的{kind}工作区，未执行 Git 操作。请核对原任务与分支后重新发起请求。") from exc

    async def bind_tool(
        self, context: TurnContext, values: dict[str, Any], *, call_id: str | None, terms: tuple[str, ...],
    ) -> str:
        """Serialize calls per turn and never repeat a completed tool call."""
        async with context.binding_lock:
            signature = json.dumps(values, sort_keys=True, ensure_ascii=False)
            if call_id and call_id in context.binding_receipts:
                original, result = context.binding_receipts[call_id]
                logger.info("workspace_binding_replay version=%s matched=%s", context.binding_version, original == signature)
                if original == signature:
                    return result
                context.binding_failed = True
                return context.target_scope.error("TARGET_MISMATCH", "同一调用编号不能更改工作目标或参数。")
            try:
                if "target" in values:
                    payload = await open_task(self._manager, self._database, context.session,
                                              values["target"], context.target_scope)
                    if hasattr(getattr(self._manager, "workspaces", None), "task_root"):
                        payload["task_root"] = self._manager.workspaces.task_root(payload["task_id"])
                    if context.task is not None and context.task.task_id is None:
                        context.session, context.runtime = context.base_workspace
                    context.binding_failed = False
                    result = json.dumps(payload, ensure_ascii=False)
                    if call_id:
                        context.binding_receipts[call_id] = signature, result
                    return result
                target = WorkTarget.model_validate(values)
                bound = await self.bind(context, target, terms=terms)
                result = json.dumps(bound.payload, ensure_ascii=False, default=str)
            except ValueError as exc:
                context.binding_failed = True
                result = context.target_scope.error(
                    exc.code if isinstance(exc, BindingError) else "BINDING_FAILED",
                    "绑定工作区失败：" + redact(str(exc), terms),
                )
            except Exception:
                logger.exception("绑定任务工作区失败")
                context.binding_failed = True
                result = context.target_scope.error("BINDING_FAILED", "无法安全准备目标工作区，请核对原目标。")
            if call_id:
                context.binding_receipts[call_id] = signature, result
            return result

    async def bind(self, context: TurnContext, target: WorkTarget, *, terms: tuple[str, ...] = ()) -> WorkspaceBindingResult:
        started = time.monotonic()
        outcome = "failed"
        try:
            result = await self._bind(context, target, terms=terms)
            outcome = "bound"
            return result
        except BindingError as exc:
            outcome = exc.code
            raise
        finally:
            logger.info(
                "workspace_binding version=%s outcome=%s duration_ms=%.1f",
                context.binding_version, outcome, (time.monotonic() - started) * 1000,
            )

    async def _bind(
        self, context: TurnContext, target: WorkTarget, *, terms: tuple[str, ...],
    ) -> WorkspaceBindingResult:
        if context.plan.awaiting_confirmation_id is not None and target.operation in {"execute", "resume"}:
            raise BindingError(
                "PLAN_AWAITING_CONFIRMATION",
                f"方案 #{context.plan.awaiting_confirmation_id} 等待用户确认，本轮不能开始实施。",
            )
        scope = context.target_scope
        if target.task_id is None:
            scope.check_repository_fallback()
        elif target.task_id != scope.task_id:
            raise BindingError("TARGET_MISMATCH", "请先用 openWorkTask 打开原任务。")
        if scope.review_id and target.review_id != scope.review_id:
            raise BindingError("TARGET_MISMATCH", "本轮不能切换审查修复目标。")
        if target.operation == "repair" and not target.review_id:
            raise ValueError("修复审查问题需要指定 review_id。")
        session, runtime = await self._bind_fn(
            self._manager, self._database, self._records, *context.base_workspace, target, scope=scope,
        )
        if target.task_id and (runtime.task.task_id != target.task_id
                               or target.session_repo_id not in (None, runtime.task.session_repo_id)):
            raise ValueError("工作区与请求的任务或仓库不匹配。")
        scope.failure = None
        scope.review_id = target.review_id
        scope.operation = target.operation
        if context.task and context.task.session_repo_id != runtime.task.session_repo_id:
            from ai_coding_harness.agent.pr_state import PrState

            context.pr = PrState()
        context.bind_workspace(session, runtime)
        if runtime.task.pull_request_id is not None:
            context.pr.refs = {"head": runtime.task.branch, "base": runtime.task.base_ref}
        if runtime.task.plan_id is not None:
            context.plan.bind(runtime.task.plan_id, delivery_only=runtime.task.plan_read_only)
        payload = {
            **runtime.task.checkpoint(),
            **(runtime.task_payload() or {}),
            "repository": getattr(getattr(session, "repo", None), "full_name", None),
            "worktree": runtime.task.repo_dir,
            "session_repo_id": runtime.task.session_repo_id,
        }
        return WorkspaceBindingResult(session=session, runtime=runtime, payload=payload)
