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
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import (
    PullRequest,
    WorkTaskRepository,
)
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.server.output_run_context import current_execution_id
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


class OpenWorkTaskTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_id: PositiveInt | None = Field(None, description="要复用的已有任务编号")
    plan_id: PositiveInt | None = Field(None, description="已确定的方案编号")
    session_repo_id: PositiveInt | None = Field(None, description="指定 PR 所属的会话仓库编号")
    pr_number: PositiveInt | None = Field(None, description="需要处理的 PR 编号")
    document: DocumentTarget | None = Field(None, description="独立文档变更，仅在创建新文档任务时传入")

    @model_validator(mode="after")
    def validate_target(self):
        if sum(bool(x) for x in (self.task_id, self.plan_id, self.pr_number, self.document)) != 1:
            raise ValueError("请选择任务、方案、PR 或独立文档中的一个目标。")
        if bool(self.pr_number) != bool(self.session_repo_id):
            raise ValueError("PR 必须同时指定 session_repo_id 和 pr_number。")
        return self


class DispatchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def without_runtime(cls, values):
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


class OpenWorkTaskArgs(DispatchArgs):
    model_config = ConfigDict(extra="forbid")
    target: OpenWorkTaskTarget = Field(description="创建或复用工作任务的唯一目标")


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


class RecordSubmissionArgs(BaseModel):
    task_id: int = Field(description="openWorkTask 返回的任务 ID。")
    commit_sha: str = Field(description="本次提交的完整 Git SHA。")
    head_sha: str = Field(default="", description="已核验的远端任务分支 HEAD SHA。仅本地提交时可省略，不代表已推送。")
    branch: str = Field(description="本地任务分支名，也是 PR 的源分支。")
    base_ref: str = Field(description="PR 的合并目标分支，须与任务基准一致且与 branch 不同。")
    summary: str = Field(description="本次提交的改动摘要。")
    merged_summary: str = Field(description="合并此前提交与本次改动后的整个任务摘要。")
    changed_files: list[str] | None = Field(
        default=None,
        description="本次提交涉及的仓库相对文件路径。",
    )
    verification: list[str] | None = Field(
        default=None,
        description="已完成的测试、构建或其他核验及其结果。",
    )


class UpdateWorkTaskArgs(BaseModel):
    task_id: int = Field(description="要更新的代码任务 ID。")
    current_summary: str | None = Field(default=None, description="更新后的任务累计摘要。")
    title: str | None = Field(default=None, description="更新后的任务标题。")
    status: str | None = Field(
        default=None,
        description="更新后的任务状态，可填 active、pr_open、merged、closed 或 cancelled。",
    )


class CloseWorkTaskArgs(BaseModel):
    task_id: int = Field(gt=0, description="用户明确要求关闭的本会话任务编号。")
    reason: str = Field(min_length=1, max_length=1000, description="关闭原因，记录用户授权和关闭目的。")


async def _settle_closed_task(ctx: WorkTaskContext, task: WorkTaskRepository, payload: dict) -> bool:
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
            return "缺少当前用户的工作区服务，未执行操作。"
        if ctx.repository_only and ("target" in values or values.get("task_id")):
            return "当前形态只能查询任务和只读分析仓库。"
        return await turn.binding_service.bind_tool(
            turn, values, call_id=getattr(runtime, "tool_call_id", None), terms=get_redact_terms(),
        )

    @tool(args_schema=GetWorkTaskArgs)
    async def getWorkTask(task_id: int | None = None, plan_id: int | None = None,
                          session_repo_id: int | None = None, pr_number: int | None = None) -> str:
        """只读查询本会话任务和仓库明细。无条件列出活跃任务，找不到返回空列表。"""
        from ai_coding_harness.db.dao.work_tasks import _session_tasks

        turn = current_turn()
        if ctx.database is None or not ctx.session.user_id or (turn and (
                turn.session.db_id != ctx.session.db_id or turn.session.user_id != ctx.session.user_id)):
            return "无法核对当前用户或会话。"
        if pr_number and not session_repo_id:
            return "查询 PR 必须指定会话仓库。"
        query = _session_tasks(ctx.session)
        if task_id:
            query = query.where(WorkTaskRepository.task_id == task_id)
        if plan_id:
            query = query.where(WorkTaskRepository.plan_id == plan_id)
        if session_repo_id:
            query = query.where(WorkTaskRepository.session_repo_id == session_repo_id)
        if pr_number:
            query = query.join(PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id).where(
                PullRequest.number == pr_number)
        if not (task_id or plan_id or pr_number):
            query = query.where(WorkTaskRepository.status.in_(dao.ACTIVE_TASK_STATUSES))
        async with ctx.database.session() as db:
            rows = await db.scalars(query.order_by(WorkTaskRepository.task_id.desc(), WorkTaskRepository.session_repo_id))
            tasks = {}
            for row in rows:
                task = tasks.setdefault(row.id, {"task_id": row.id, "plan_id": row.plan_id, "title": row.title,
                                                 "status": row.status, "source": row.task.source, "repositories": []})
                task["repositories"].append(dao.work_task_payload(row, await dao.submissions_for(db, row.id, row.session_repo_id)))
            return _json(list(tasks.values()))

    @tool(args_schema=OpenWorkTaskArgs)
    async def openWorkTask(target: OpenWorkTaskTarget, runtime: ToolRuntime = None) -> str:
        """只创建或复用并绑定任务，不启动方案，不授予写权限。"""
        return await dispatch(runtime, target=target.model_dump(exclude_none=True))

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
        """仅当用户明确授权时启动或重试实施、处理 PR 或修改文档。审查修复传 review_id。"""
        return await dispatch(runtime, task_id=task_id, session_repo_id=session_repo_id, review_id=review_id,
                              operation="repair" if review_id else "execute")

    @tool(args_schema=RecordSubmissionArgs)
    async def recordTaskSubmission(
        task_id: int,
        commit_sha: str,
        branch: str,
        base_ref: str,
        summary: str,
        merged_summary: str,
        head_sha: str = "",
        changed_files: list[str] | None = None,
        verification: list[str] | None = None,
    ) -> str:
        """Persist coder's commit/push result and update the cumulative task summary."""
        active = snapshot()
        if active is None:
            return "提交记录未保存：当前轮次未绑定目标仓库。"
        ctx = active
        if not ctx.matches(task_id) or ctx.task.operation == "verify":
            return "提交记录未保存：任务与本轮绑定不一致。"
        values = {
            "commit_sha": commit_sha.strip(),
            "branch": branch.strip(),
            "summary": summary.strip(),
            "merged_summary": merged_summary.strip(),
        }
        missing = [key for key, value in values.items() if not value]
        if missing:
            return "提交记录未保存：缺少 " + "、".join(missing)
        if ctx.branch is not None and (values["branch"], base_ref.strip()) != (
            ctx.branch,
            ctx.base_ref,
        ):
            return "提交记录与本轮方案工作区的分支不一致。"
        try:
            async with ctx.database.session() as db:
                result = await dao.append_task_submission(
                    db,
                    session=ctx.session,
                    session_repo_id=ctx.session_repo_id,
                    plan_id=ctx.plan_id,
                    task_id=task_id,
                    commit_sha=values["commit_sha"],
                    head_sha=head_sha.strip(),
                    branch=values["branch"],
                    base_ref=base_ref.strip(),
                    summary=values["summary"],
                    merged_summary=values["merged_summary"],
                    changed_files=changed_files or [],
                    verification=verification or [],
                )
                if result is None:
                    return f"提交记录未保存：当前仓库没有任务 #{task_id}。"
                task, _ = result
                payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id, task.session_repo_id))
        except ValueError as exc:
            return f"提交记录未保存：{exc}"
        _set_task(ctx, payload)
        return _json(payload)

    @tool(args_schema=UpdateWorkTaskArgs)
    async def updateWorkTask(
        task_id: int,
        current_summary: str | None = None,
        title: str | None = None,
        status: str | None = None,
    ) -> str:
        """Update the main-owned task summary, title, or lifecycle status."""
        active = snapshot()
        if active is None:
            return "任务未更新：当前轮次未绑定目标仓库。"
        ctx = active
        if not ctx.matches(task_id):
            return "任务未更新：任务与本轮绑定不一致。"
        allowed = {"active", "pr_open", "merged", "closed", "cancelled"}
        if status is not None and status not in allowed:
            return "任务未更新：status 只能是 active / pr_open / merged / closed / cancelled。"
        try:
            async with ctx.database.session() as db:
                task = await dao.update_work_task(
                    db,
                    session=ctx.session,
                    session_repo_id=ctx.session_repo_id,
                    plan_id=ctx.plan_id,
                    task_id=task_id,
                    current_summary=current_summary,
                    title=title,
                    status=status,
                    execution_id=current_execution_id.get(),
                )
                if task is None:
                    return f"任务未更新：当前仓库没有任务 #{task_id}。"
                payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id, task.session_repo_id))
        except ValueError as exc:
            return _json({"ok": False, "code": "TASK_STATE_BLOCKED", "reason": str(exc), "task_id": task_id})
        if task.status not in dao.ACTIVE_TASK_STATUSES:
            payload["credentials_cleanup_requested"] = await _settle_closed_task(ctx, task, payload)
        else:
            _set_task(ctx, payload)
        return _json(payload)

    @tool(args_schema=CloseWorkTaskArgs)
    async def closeWorkTask(task_id: int, reason: str) -> str:
        """Close the user's explicitly numbered task without binding a code workspace.

        Call alone after the user authorizes closure. Preserve its plan, PR and files.
        Interpret authorization from the conversation before calling this tool.
        The tool checks persisted ownership and lifecycle state.
        """
        active = snapshot()
        if active is None:
            return _json({"ok": False, "code": "TASK_STATE_BLOCKED", "reason": "当前轮次会话不匹配。"})
        ctx = active
        if ctx.repository_only:
            return _json({"ok": False, "code": "TASK_STATE_BLOCKED", "reason": "当前形态不能关闭工作任务。"})
        if not reason.strip():
            return _json({"ok": False, "code": "INVALID_CLOSE_REQUEST", "reason": "关闭原因不能为空。"})
        try:
            async with ctx.database.session() as db:
                task = await dao.close_work_task(
                    db, session=ctx.session, task_id=task_id, execution_id=current_execution_id.get(),
                )
                if task is None:
                    raise ValueError("当前用户及会话下未找到该任务。")
            # Confirm the committed result before reporting closure or revoking the binding.
            async with ctx.database.session() as db:
                task = await dao.get_task_by_id(db, session=ctx.session, task_id=task_id)
                if task is None or task.status in dao.ACTIVE_TASK_STATUSES or task.finished_at is None:
                    raise ValueError("未能确认任务终态，请重新查询。")
                payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id, task.session_repo_id))
        except ValueError as exc:
            return _json({"ok": False, "code": "TASK_STATE_BLOCKED", "reason": str(exc), "task_id": task_id})
        cleanup = await _settle_closed_task(ctx, task, payload)
        return _json({
            "ok": True, **payload, "reason": reason.strip(),
            "actor_user_id": ctx.session.request_actor_id or ctx.session.user_id,
            "credentials_cleanup_requested": cleanup,
        })

    return [getWorkTask, openWorkTask, inspectRepository, prepareTaskRepository, startTaskGit, startTaskWork, recordTaskSubmission, updateWorkTask, closeWorkTask]


__all__ = ["WorkTaskContext", "build_work_task_tools"]
