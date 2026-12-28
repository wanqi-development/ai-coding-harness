"""Main-agent tools for one durable code task and its coder submissions."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from ai_coding_harness.agent.turn_context import TurnContext, current_task, current_turn
from ai_coding_harness.core.tool_errors import invalid_arguments, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import WorkTask
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.server.output_run_context import current_execution_id
from ai_coding_harness.server.pull_tracking import refresh_task_pulls
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.tools.command_credentials import discard_task_credentials

if TYPE_CHECKING:
    from ai_coding_harness.session.workspace import Workspace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkTaskContext:
    database: Database
    session: Session
    repo_dir: str | None = None
    temporary_credentials: TemporaryCredentials | None = None
    repository_only: bool = False
    workspace: Workspace | None = None
    settings: Any = None

    def active(self) -> WorkTaskContext | None:
        turn = current_turn()
        if not isinstance(turn, TurnContext):
            return None if self.settings is not None else self
        if turn.session.db_id != self.session.db_id:
            return None
        if (self.session.user_id is not None
                and turn.session.user_id != self.session.user_id):
            return None
        return replace(self, session=turn.session, workspace=turn.workspace,
                       repo_dir=turn.task.repo_dir if turn.task else None)

    @property
    def task(self) -> TaskContext | None:
        bound = current_task()
        if self.workspace is None:
            return bound
        scoped = self.workspace.task
        if bound and (bound.session_id, bound.session_repo_id, bound.repo_dir) == (
            scoped.session_id, scoped.session_repo_id, scoped.repo_dir,
        ):
            return bound
        return scoped

    @property
    def session_repo_id(self) -> int:
        if self.task is not None:
            return self.task.session_repo_id
        binding = self.session.target_binding
        if binding is None:
            raise ValueError("请明确指定本会话的仓库绑定 ID。")
        return binding.id

    @property
    def plan_id(self) -> int | None:
        return self.task.plan_id if self.task else None

    @property
    def branch(self) -> str | None:
        return self.task.branch if self.task and self.plan_id is not None else None

    @property
    def base_ref(self) -> str | None:
        return self.task.base_ref if self.task else None

    def matches(self, task_id: int) -> bool:
        task = self.task
        bound = current_task()
        if bound is not None and bound is not task:
            return False
        return task is not None and task.task_id == task_id


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _set_task(ctx: WorkTaskContext, payload: dict) -> None:
    context = current_turn()
    if context is None:
        return
    from ai_coding_harness.session.workspace import Workspace

    previous = ctx.task
    if context.task is not None and previous is not context.task:
        return  # A tool assembled for a different workspace cannot replace the active binding.
    if "repositories" in payload:
        if not previous or previous.task_id != payload["task_id"]:
            return
        selected = next((row for row in payload["repositories"]
                         if row["session_repo_id"] == previous.session_repo_id), None)
        if selected is None:
            return
        payload = {**payload, **selected}
    directory = previous.repo_dir if previous else ctx.repo_dir
    if not directory:
        return
    task = TaskContext(
        session_id=ctx.session.db_id, session_repo_id=payload["session_repo_id"],
        repo_dir=directory, task_id=payload["task_id"], plan_id=payload["plan_id"],
        pull_request_id=payload["pull_request_id"], branch=payload["branch"] or None,
        base_ref=payload["base_ref"] or None, operation=previous.operation if previous else None,
        pr_number=previous.pr_number if previous else payload.get("pr_number"),
    )
    if previous and previous.operation == "repair":
        task = replace(previous, progress_sha=payload["latest_commit_sha"])
    workspace = context.workspace or Workspace(context.runtime.sandbox, context.runtime.backend, task)
    context.bind_workspace(ctx.session, workspace.with_task(task, payload))


class DocumentTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    session_repo_ids: list[PositiveInt] = Field(min_length=1, description="本次文档修改涉及的会话仓库编号")
    requirement: str = Field(min_length=1, description="用户明确要求的独立文档变更")


class _OpenTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ExistingTaskTarget(_OpenTarget):
    task_id: PositiveInt = Field(description="要复用的已有任务编号")


class PlanTaskTarget(_OpenTarget):
    plan_id: PositiveInt = Field(description="已确定的方案编号")


class PullRequestTaskTarget(_OpenTarget):
    session_repo_id: PositiveInt = Field(description="指定 PR 所属的会话仓库编号")
    pr_number: PositiveInt = Field(description="需要处理的 PR 编号")


class DocumentTaskTarget(_OpenTarget):
    document: DocumentTarget = Field(description="独立文档变更，仅在创建新文档任务时传入")


# Required keys and extra="forbid" make the four JSON Schema alternatives disjoint.
WorkTaskTarget = ExistingTaskTarget | PlanTaskTarget | PullRequestTaskTarget | DocumentTaskTarget


class DispatchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def without_runtime(cls, values):
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


class OpenWorkTaskArgs(DispatchArgs):
    target: WorkTaskTarget = Field(description="创建或复用任务，已有任务、方案、PR、独立文档四选一，不混用字段")


class GetWorkTaskArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: PositiveInt | None = Field(None, description="任务编号")
    plan_id: PositiveInt | None = Field(None, description="关联的方案编号")
    session_repo_id: PositiveInt | None = Field(None, description="按会话仓库筛选，查询 PR 时必填")
    pr_number: PositiveInt | None = Field(None, description="该仓库下的 PR 编号")


class RepositoryArgs(DispatchArgs):
    model_config = ConfigDict(extra="forbid")
    session_repo_id: PositiveInt = Field(description="要只读分析或同步的会话仓库编号")


class TaskRepositoryArgs(DispatchArgs):
    model_config = ConfigDict(extra="forbid")
    task_id: PositiveInt = Field(description="本轮已打开的任务编号")
    session_repo_id: PositiveInt | None = Field(None, description="多仓任务必须指定目标会话仓库，单仓可省略")


class StartWorkArgs(TaskRepositoryArgs):
    review_id: PositiveInt | None = Field(None, description="仅修复已有审查时指定对应审查编号")


class UpdateWorkTaskArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: int = Field(description="要更新的代码任务 ID。")
    current_summary: str | None = Field(default=None, description="更新后的任务累计摘要。")
    title: str | None = Field(default=None, description="更新后的任务标题。")

    @model_validator(mode="after")
    def validate_metadata(self):
        if not (self.title or self.current_summary) or "" in (self.title, self.current_summary):
            raise ValueError("请提供非空的标题或任务摘要。")
        return self


class CloseWorkTaskArgs(BaseModel):
    task_id: int = Field(gt=0, description="用户明确要求关闭的本会话任务编号。")
    reason: str = Field(min_length=1, max_length=1000, description="关闭原因，记录用户授权和关闭目的。")


async def _settle_closed_task(ctx: WorkTaskContext, task: WorkTask, payload: dict) -> bool:
    """Revoke this turn's bound task and retry only that task's credential cleanup."""
    turn = current_turn()
    if turn and turn.task and turn.task.task_id == task.id:
        _set_task(ctx, payload)
        turn.binding_failed = True
        turn.plan.confirmed_plan_id = None
        turn.pr.refs = None
    if ctx.temporary_credentials is None:
        return True
    try:
        await discard_task_credentials(ctx.temporary_credentials, ctx.database, task)
    except Exception:  # noqa: BLE001 - cleanup failure must preserve the committed terminal state
        logger.warning("Task credential cleanup deferred: task_id=%s", task.id)
        return False
    return True


def build_work_task_tools(ctx: WorkTaskContext) -> list[BaseTool]:
    def snapshot() -> WorkTaskContext | None:
        return ctx.active()

    async def dispatch(runtime, **values):
        from ai_coding_harness.tools.context import get_redact_terms

        turn = current_turn()
        if (turn is None or turn.binding_service is None or turn.session.db_id != ctx.session.db_id
                or not turn.session.user_id or turn.session.user_id != ctx.session.user_id):
            return tool_error("WORKSPACE_UNAVAILABLE", "缺少当前用户的工作区服务，未执行操作。")
        if ctx.repository_only and ("target" in values or values.get("task_id")):
            return tool_error("READ_ONLY", "当前形态只能查询任务和只读分析仓库。")
        return await turn.binding_service.bind_tool(
            turn, values, call_id=getattr(runtime, "tool_call_id", None), terms=get_redact_terms(),
        )

    @tool(args_schema=GetWorkTaskArgs)
    async def getWorkTask(task_id: int | None = None, plan_id: int | None = None,
                          session_repo_id: int | None = None, pr_number: int | None = None) -> str:
        """只读查询本会话任务和仓库明细。无条件列出活跃任务，找不到返回空列表。"""
        turn = current_turn()
        if ctx.database is None or not ctx.session.user_id or (turn and (
                turn.session.db_id != ctx.session.db_id or turn.session.user_id != ctx.session.user_id)):
            return tool_error("SESSION_MISMATCH", "无法核对当前用户或会话。")
        if pr_number and not session_repo_id:
            return tool_error("INVALID_ARGUMENTS", "查询 PR 必须指定会话仓库。")
        async with ctx.database.session() as db:
            tasks = await dao.list_work_tasks(
                db, session=ctx.session, task_id=task_id, plan_id=plan_id,
                session_repo_id=session_repo_id, pr_number=pr_number,
            )
            return _json([dao.work_task_payload(task, await dao.submissions_for(db, task.id)) for task in tasks])

    @tool(args_schema=OpenWorkTaskArgs)
    async def openWorkTask(target: WorkTaskTarget, runtime: ToolRuntime = None) -> str:
        """唯一创建或复用并绑定任务的入口。目标明确时直接打开，目标不明确先用 getWorkTask 查询。不启动方案，不授予写权限。"""
        return await dispatch(runtime, target=target.model_dump())

    @tool(args_schema=RepositoryArgs)
    async def inspectRepository(session_repo_id: int, runtime: ToolRuntime = None) -> str:
        """准备基础仓库用于只读分析、PR 查询或审查；不创建工作任务。"""
        return await dispatch(runtime, session_repo_id=session_repo_id, operation="verify")

    @tool(args_schema=TaskRepositoryArgs)
    async def prepareTaskRepository(task_id: int, session_repo_id: int | None = None, runtime: ToolRuntime = None) -> str:
        """按需准备任务仓库用于只读核验、审查或已有提交的 PR 交付，不启动方案。"""
        return await dispatch(runtime, task_id=task_id, session_repo_id=session_repo_id, operation="verify")

    @tool(args_schema=TaskRepositoryArgs)
    async def startTaskGit(task_id: int, session_repo_id: int | None = None, runtime: ToolRuntime = None) -> str:
        """仅在授权 Git 操作时复用已准备的工作区，不创建任务、不启动或重试方案。"""
        return await dispatch(runtime, task_id=task_id, session_repo_id=session_repo_id, operation="deliver")

    @tool(args_schema=StartWorkArgs)
    async def startTaskWork(task_id: int, session_repo_id: int | None = None,
                            review_id: int | None = None, runtime: ToolRuntime = None) -> str:
        """为执行中的方案、PR 或文档任务准备工作区，不改变方案状态。审查修复传 review_id。"""
        return await dispatch(runtime, task_id=task_id, session_repo_id=session_repo_id, review_id=review_id,
                              operation="repair" if review_id else "execute")

    @tool(args_schema=UpdateWorkTaskArgs)
    async def updateWorkTask(
        task_id: int,
        current_summary: str | None = None,
        title: str | None = None,
    ) -> str:
        """Update the main-owned task summary or title only."""
        active = snapshot()
        if active is None:
            return tool_error("WORKSPACE_REQUIRED", "任务未更新：当前轮次未绑定目标仓库。")
        ctx = active
        turn = current_turn()
        opened = (turn and not turn.binding_failed and not turn.target_scope.failure
                  and turn.target_scope.task_id == task_id and not ctx.repository_only)
        if not ctx.matches(task_id) and not opened:
            return tool_error("TASK_MISMATCH", "任务未更新：任务与本轮绑定不一致。")
        try:
            async with ctx.database.session() as db:
                task = await dao.update_work_task(
                    db, session=ctx.session,
                    task_id=task_id,
                    current_summary=current_summary,
                    title=title,
                )
                if task is None:
                    return tool_error("TASK_NOT_FOUND", f"任务未更新：当前仓库没有任务 #{task_id}。")
                payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id))
        except ValueError as exc:
            return tool_error("TASK_STATE_BLOCKED", str(exc), task_id=task_id)
        _set_task(ctx, payload)
        return _json(payload)

    @tool(args_schema=CloseWorkTaskArgs)
    async def closeWorkTask(task_id: int, reason: str) -> str:
        """Close the user's explicitly numbered task without binding a code workspace.

        Call alone after the user authorizes closure. Close unfinished plans and preserve completed plans, PRs and files.
        Interpret authorization from the conversation before calling this tool.
        The tool checks persisted ownership and lifecycle state.
        """
        active = snapshot()
        if active is None:
            return tool_error("TASK_STATE_BLOCKED", "当前轮次会话不匹配。")
        ctx = active
        if ctx.repository_only:
            return tool_error("TASK_STATE_BLOCKED", "当前形态不能关闭工作任务。")
        if not reason.strip():
            return tool_error("INVALID_CLOSE_REQUEST", "关闭原因不能为空。")
        try:
            links = await refresh_task_pulls(ctx.database, ctx.session, task_id=task_id, settings=ctx.settings)
            async with ctx.database.session() as db:
                task = await dao.close_work_task(
                    db, session=ctx.session, task_id=task_id, execution_id=current_execution_id.get(),
                    expected_links=links,
                )
                if task is None:
                    raise ValueError("当前用户及会话下未找到该任务。")
            # Confirm the committed result before reporting closure or revoking the binding.
            async with ctx.database.session() as db:
                task = await dao.get_task_by_id(db, session=ctx.session, task_id=task_id)
                if task is None or task.status in dao.ACTIVE_TASK_STATUSES or task.finished_at is None:
                    raise ValueError("未能确认任务终态。")
                payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id))
        except ValueError as exc:
            return tool_error("TASK_STATE_BLOCKED", str(exc), task_id=task_id)
        cleanup = await _settle_closed_task(ctx, task, payload)
        return _json({
            "ok": True, **payload, "reason": reason.strip(),
            "actor_user_id": ctx.session.request_actor_id or ctx.session.user_id,
            "credentials_cleanup_requested": cleanup,
        })

    tools = [
        getWorkTask, openWorkTask, inspectRepository, prepareTaskRepository,
        startTaskGit, startTaskWork, updateWorkTask, closeWorkTask,
    ]
    for item in tools:
        item.handle_validation_error = invalid_arguments
    return tools


__all__ = ["WorkTaskContext", "build_work_task_tools"]
