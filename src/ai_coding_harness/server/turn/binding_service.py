"""Application service for resolving and binding a model-selected work target."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

from ai_coding_harness.agent.turn_context import ResourceKey, TurnContext
from ai_coding_harness.core.tool_errors import BindingError, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.server.pull_tracking import needs_pull_check, refresh_task_pulls
from ai_coding_harness.server.task_git import TaskGit, WorkspaceMismatch
from ai_coding_harness.session.context import Session, require_repository_access
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace

from .records import TurnRecords
from .task_target import WorkTarget, bind_work_target
from .work_task_service import describe_task, open_task

logger = logging.getLogger(__name__)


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
            if "repository_id" in execution:
                entity = execution["repository_id"]
                if type(entity) is not int or session.get_repository(binding_id).repository_id != entity:
                    raise ValueError("approval repository changed")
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
        except WorkspaceMismatch:
            raise
        except ValueError as exc:
            raise ValueError(f"无法核对审批对应的{kind}工作区，未执行 Git 操作。") from exc

    async def bind_tool(
        self, context: TurnContext, values: dict[str, Any], *, call_id: str | None, terms: tuple[str, ...],
    ) -> str:
        async with context.binding_lock:
            signature = hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if context.task_closed:
                return tool_error("TASK_CLOSED", "本轮任务已结束。")
            if call_id and call_id in context.binding_receipts:
                original, result = context.binding_receipts[call_id]
                if original == signature:
                    return result
                return tool_error("TARGET_MISMATCH", "同一调用编号不能更改工作目标或参数。")
            try:
                payload = await open_task(self._manager, self._database, context.session, values["target"], context)
            except BindingError as exc:
                return tool_error(exc.code, redact(str(exc), terms), **exc.details)
            except ValueError as exc:
                return tool_error("BINDING_FAILED", redact(str(exc), terms))
            except Exception:
                logger.exception("打开工作任务失败")
                return tool_error("BINDING_FAILED", "无法确认任务打开结果。")
            result = json.dumps(payload, ensure_ascii=False)
            if call_id:
                context.binding_receipts[call_id] = signature, result
            return result

    async def recover(self, turn, task_id, key, call_id):
        from .branch_recovery import recover_branch

        async with turn.resource_locks.setdefault((task_id, key), asyncio.Lock()):
            return await recover_branch(self._database, self._manager, turn, task_id, key, call_id)

    async def snapshot(self, session, task_id):
        async with self._database.session() as db:
            task = await dao.get_task_by_id(db, session=session, task_id=task_id)
            return await describe_task(self._manager, db, session, task)

    async def check_remote(self, turn, *, observe=False):
        """Preflight pins the original version. Postflight only observes, never retries a push."""
        workspace = turn.workspace
        if not workspace or not workspace.source or not workspace.task.source_sha:
            raise ValueError("缺少已核验的 PR 来源版本。")
        try:
            verified = await self._manager.workspaces.sync_source(
                turn.session, workspace, expected=None if observe else workspace.task.source_sha,
                allow_advance=False,
            )
        except (ValueError, OSError, RuntimeError, TimeoutError):
            if turn.workspace is workspace:
                turn.bind_workspace(turn.session, replace(workspace, source=replace(workspace.source, relation="unverified")))
            raise
        if turn.workspace is not workspace:
            raise ValueError("核验期间任务工作区已变化。")
        turn.bind_workspace(turn.session, verified)
        return verified.source

    async def inspect_task(self, turn, query):
        from .qa_read import inspect_task

        return await inspect_task(self._database, turn, query)

    @asynccontextmanager
    async def execution(self, turn: TurnContext, key: ResourceKey, *, shared: bool):
        pair = turn.resources.get(key)
        if not pair or not self._database:
            raise BindingError("WORKSPACE_UNAVAILABLE", "无法锁定任务工作区。")
        guard = TaskGit.bound(*pair)
        async with self._database.workspace_execution(guard.directory, shared=shared):
            current = turn.resources.get(key)
            if (turn.task_closed or turn.task_id != key[0] or not current
                    or current[1].sandbox is not pair[1].sandbox or current[0].user_id != pair[0].user_id
                    or current[0].db_id != pair[0].db_id or current[0].target_binding != pair[0].target_binding
                    or TaskGit.bound(*current) != guard):
                raise BindingError("WORKSPACE_UNAVAILABLE", "等待期间任务工作区绑定已变化。")
            with turn.use_resource(key):
                # Mutating tools already check the worktree in BoundaryMiddleware._guarded.
                if shared:
                    await guard.check(turn.workspace.sandbox)
                yield

    async def prepare(
        self, turn: TurnContext, key: int, *, base=False, existing=False, check_under_lock=False,
        source_checks: dict[ResourceKey, int] | None = None,
    ):
        """Resolve one physical resource. A failed preparation never enters the cache."""
        session, runtime = turn.base_workspace
        task_id = None if base else turn.task_id
        if not base and (not task_id or turn.task_closed):
            raise BindingError("TASK_REQUIRED", "当前操作需要已打开的活跃任务。")
        binding = session.get_repository(key)
        resource = (task_id, key)
        async with turn.resource_locks.setdefault(resource, asyncio.Lock()):
            await require_repository_access(self._database, session, binding)
            operation = "verify"
            if task_id:
                snapshot = await self.snapshot(session, task_id)
                row = next((r for r in snapshot["repositories"] if r["session_repo_id"] == key), None)
                if not row or row["repository_id"] != binding.repository_id:
                    raise BindingError("REPOSITORY_MISMATCH", "目标仓库不属于本轮任务。")
                sync = turn.pull_sync.get(binding.repository_id)
                pull_id = row["pull_request_id"]
                if sync and pull_id and needs_pull_check(sync, pull_id):
                    try:
                        await refresh_task_pulls(
                            self._database, session, turn=turn, task_id=task_id, binding_id=key,
                            factory=self._manager.workspaces.pull_tracker,
                        )
                    except ValueError as exc:
                        raise BindingError("PR_SYNC_FAILED", "目标仓库的关联 PR 无法核验。") from exc
                    snapshot = await self.snapshot(session, task_id)
                    row = next((r for r in snapshot["repositories"] if r["session_repo_id"] == key), None)
                    if not row or row["repository_id"] != binding.repository_id or row["pull_request_id"] != pull_id:
                        raise BindingError("REPOSITORY_MISMATCH", "核验期间任务仓库或 PR 关联已变化。")
                if existing and not row["prepared"]:
                    raise BindingError("WORKSPACE_REQUIRED", "此操作需要已有的任务工作区。")
                plan_id = snapshot["plan_id"]
                preclaim = (plan_id and snapshot["plan_status"] in {"pending", "failed"}
                            and turn.plan.confirmed_plan_id == plan_id and plan_id in turn.plan.pending_versions)
                if plan_id and snapshot["plan_status"] != "executing" and not preclaim:
                    if not row["prepared"] or snapshot["plan_status"] not in {"failed", "pending", "done"}:
                        raise BindingError("PLAN_NOT_EXECUTING", "方案未执行，无法准备实施工作区。")
                    operation = "deliver"
                else:
                    operation = "execute"
            cached = turn.resources.get(resource)
            if cached and base:
                scoped, workspace = cached
                version = workspace.base_version
                configured = self._manager.workspaces.configured_branch(session.for_repository(key))
                if (scoped.target_binding == binding and workspace.sandbox is runtime.sandbox
                        and version and version.configured == configured):
                    await workspace.check_base(scoped.repo.web_url)
                    return resource
            expected = turn.resumed_source[1] if turn.resumed_source and turn.resumed_source[0] == resource else None
            if cached and task_id:
                task = cached[1].task
                if (
                    row["prepared"] and task.operation == operation and task.branch == row["branch"]
                    and task.base_ref == row["base_ref"] and task.repo_dir == row["worktree"]
                    and task.plan_id == snapshot["plan_id"] and cached[0].target_binding == binding
                    and cached[1].sandbox is runtime.sandbox
                    and (not pull_id or (cached[1].source and cached[1].source.relation != "unverified"))
                    and task.pull_request_id == row["pull_request_id"] and row["pr_state"] not in {"closed", "merged"}
                ):
                    if pull_id and (expected or (source_checks is not None and source_checks.get(resource) != pull_id)):
                        # The caller has not acquired its tool lock yet. A read can require a fast-forward.
                        async with self._database.workspace_execution(task.repo_dir, shared=False):
                            if turn.resources.get(resource) is not cached:
                                raise BindingError("WORKSPACE_UNAVAILABLE", "等待同步期间任务工作区已变化。")
                            workspace = await self._manager.workspaces.sync_source(
                                *cached, expected=expected, allow_advance=expected is None,
                            )
                            cached = turn.resources[resource] = cached[0], workspace
                            if expected:
                                turn.resumed_source = None
                        await self._record_source(turn, resource, binding, workspace, source_checks)
                    # Do not inspect Git while another tool is modifying this checkout.
                    if check_under_lock:
                        return resource
                    try:
                        await TaskGit.bound(*cached).check(runtime.sandbox)
                    except WorkspaceMismatch as exc:
                        if turn.resources.get(resource) is cached:
                            del turn.resources[resource]
                        raise BindingError("WORKSPACE_UNAVAILABLE", str(exc)) from exc
                    return resource

            if expected:
                raise BindingError("WORKSPACE_UNAVAILABLE", "审批对应的来源工作区已变化，不能重新绑定。")
            scoped, workspace = await self._bind_fn(
                self._manager, self._database, self._records, session, runtime,
                WorkTarget(task_id=task_id, session_repo_id=key, operation=operation,
                           plan_id=turn.plan.confirmed_plan_id if task_id and operation == "execute" else None),
                **({"notify": turn.events.workspace_notice} if base else {}),
            )
            task = workspace.task
            if ((task.task_id, task.session_repo_id) != resource or task.session_id != session.db_id
                    or scoped.user_id != session.user_id or scoped.db_id != session.db_id
                    or scoped.target_binding != binding or workspace.sandbox is not runtime.sandbox):
                raise BindingError("REPOSITORY_MISMATCH", "工作区身份与请求不匹配。")
            if task_id:
                if task.repo_dir != row["worktree"] or task.plan_id != snapshot["plan_id"]:
                    raise BindingError("REPOSITORY_MISMATCH", "工作区路径或方案与任务不匹配。")
                for item in turn.opened_task["repositories"]:
                    if item["session_repo_id"] == key:
                        item.update(prepared=True, branch=task.branch, base_ref=task.base_ref)
            turn.resources[resource] = scoped, workspace
            if task_id and pull_id:
                await self._record_source(turn, resource, binding, workspace, source_checks)
            return resource

    @staticmethod
    async def _record_source(turn, resource, binding, workspace, source_checks):
        source = workspace.source
        if not source or source.relation == "unverified":
            raise BindingError("PR_SYNC_FAILED", "未取得可信的 PR 来源版本。")
        if source_checks is not None:
            source_checks[resource] = workspace.task.pull_request_id
        if source.relation == "advanced" and turn.events.workspace_notice:
            await turn.events.workspace_notice(f"任务 {resource[0]} · {binding.full_name} {source.message}")

    async def step_repository(self, turn, plan_id, step_id):
        from ai_coding_harness.db.models import PlanStep

        if not plan_id or plan_id != turn.opened_task.get("plan_id"):
            raise BindingError("PLAN_MISMATCH", "步骤与本轮任务的方案不一致。")
        async with self._database.session() as db:
            step = await db.get(PlanStep, (plan_id, step_id))
            if step is None:
                raise BindingError("STEP_NOT_FOUND", "指定步骤不存在。")
            return step.session_repo_id
