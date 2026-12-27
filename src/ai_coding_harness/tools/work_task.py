"""Main-agent tools for one durable code task and its coder submissions."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ai_coding_harness.agent.pr_state import PrState
from ai_coding_harness.agent.target_scope import BindingError, TargetScope, select_target
from ai_coding_harness.agent.turn_context import TurnContext, current_pr, current_task, current_turn
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import (
    Plan,
    PullRequest,
    SessionRepository,
    TaskSubmission,
    WorkTaskRepository,
)
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.server.output_run_context import current_execution_id
from ai_coding_harness.server.pr_workspace import pull_head, pull_refs
from ai_coding_harness.server.pull_tracking import PullTracker
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.task_context import TaskContext, TaskOperation
from ai_coding_harness.tools.command_credentials import discard_task_credentials
from ai_coding_harness.tools.pr_client import PrLookupError

if TYPE_CHECKING:
    from ai_coding_harness.session.workspace import Workspace

WORK_TARGET_INTERRUPT = "bind_work_target"

TASK_RELATION = Literal["same", "new", "unclear"]
ChangeKind = Literal["code", "documentation", "git"]
WorkAction = Literal[
    "execute", "resume", "retry", "verify", "deliver", "repair", "fix_pr", "document"
]
PLAN_REQUIRED_MESSAGE = "新功能或独立新 Bug 修复须先由 Plan 规划并确认，再指定 plan_id 实施。纯文档或 Git 操作请明确 change_kind。"
_CurrentTask = tuple[WorkTaskRepository, list[TaskSubmission]]
_PullTarget = tuple[dict, PullRequest]
_TERMINAL_PULL_STATES = {"merged", "closed"}
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkTaskContext:
    database: Database
    session: Session
    pulls: PullTracker | None = None
    repo_dir: str | None = None
    temporary_credentials: TemporaryCredentials | None = None
    bind_worktree: bool = False
    repository_only: bool = False
    target_scope: TargetScope | None = None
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
        if turn.workspace is None or turn.session.repo is None:
            if self.bind_worktree and turn.workspace is None:
                return replace(self, session=turn.session, workspace=None, target_scope=turn.target_scope)
            if self.settings is None and not self.bind_worktree:
                return self
            return None
        task = turn.task
        from ai_coding_harness.server.pull_tracking import PullTracker
        from ai_coding_harness.tools.git import build_git_client

        client = build_git_client(self.settings, turn.session.repo) if self.settings is not None else None
        pulls = self.pulls
        if client is not None:
            pulls = PullTracker(
                self.settings, self.database, turn.session.repo, turn.session.db_id, client,
                runtime=turn.runtime, repo_url=f"{turn.session.repo.web_url}.git", repo_dir=task.repo_dir,
            )
        return replace(
            self, session=turn.session, workspace=turn.workspace,
            repo_dir=task.repo_dir, target_scope=turn.target_scope, pulls=pulls,
        )

    def check_plain_task(self) -> None:
        turn = current_turn()
        scope = self.target_scope or (turn.target_scope if turn else None)
        if scope:
            scope.check_repository_fallback()

    @property
    def needs_repository(self) -> bool:
        return self.task is None and self.session.target_binding is None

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
        return task is None or task.task_id in (None, task_id)


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _repository_tasks(db, ctx: WorkTaskContext) -> list[WorkTaskRepository]:
    if ctx.plan_id is not None:
        task = await dao.get_task_by_plan(
            db,
            session=ctx.session,
            session_repo_id=ctx.session_repo_id,
            plan_id=ctx.plan_id,
        )
        return [task] if task else []
    return await dao.list_repository_tasks(
        db, session=ctx.session, session_repo_id=ctx.session_repo_id
    )


async def _candidates(ctx: WorkTaskContext, *, pr_number: int | None = None) -> list[WorkTaskRepository]:
    async with ctx.database.session() as db:
        tasks = await _repository_tasks(db, ctx)
        if pr_number is None:
            return tasks
        matches = []
        for task in tasks:
            pull = (
                await db.get(PullRequest, task.pull_request_id)
                if task.pull_request_id is not None
                else None
            )
            if pull is not None and pull.number == pr_number:
                matches.append(task)
        return matches


async def _with_submissions(ctx: WorkTaskContext, task: WorkTaskRepository) -> _CurrentTask:
    async with ctx.database.session() as db:
        return task, await dao.submissions_for(db, task.id, task.session_repo_id)


def _task_choices(tasks: list[WorkTaskRepository]) -> str:
    return _json(
        {
            "message": "有多个活跃任务，请明确指定 task_id。",
            "tasks": dao.work_task_candidates(tasks),
        }
    )


def _task_payload(current: _CurrentTask) -> dict[str, Any]:
    task, submissions = current
    return dao.work_task_payload(task, submissions)


async def _lookup_linked_pull(
    ctx: WorkTaskContext,
    pull_id: int,
    *,
    pr_number: int | None = None,
) -> _PullTarget:
    if ctx.pulls is None:
        raise PrLookupError("当前工作区无法核对任务绑定的 PR。")
    binding = ctx.session.get_repository(ctx.session_repo_id)
    async with ctx.database.session() as db:
        pull = await db.get(PullRequest, pull_id)
        if (
            pull is None
            or pull.platform != binding.platform
            or pull.repo_owner.casefold() != binding.owner.casefold()
            or pull.repo_name.casefold() != binding.name.casefold()
        ):
            raise PrLookupError("无法确认当前任务绑定的 PR，请核对任务。")
        number = pull.number
    if pr_number is not None and pr_number != number:
        raise PrLookupError(f"当前任务绑定的是 PR #{number}；请先确认要处理的任务。")
    return await ctx.pulls.lookup(number)


def _pull_branches(raw: dict) -> tuple[str, str]:
    head, _ = pull_head(raw)
    base = raw.get("base")
    destination = str(base.get("ref") or "").strip() if isinstance(base, dict) else ""
    if not head or not destination or head == destination:
        raise PrLookupError(f"PR #{raw.get('number')} 的源分支或目标分支不可用。")
    return head, destination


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


async def _bind(
    ctx: WorkTaskContext,
    state: PrState | None,
    payload: dict,
    target: _PullTarget | None,
) -> dict | str:
    if ctx.branch is not None and target is not None:
        if _pull_branches(target[0]) != (ctx.branch, ctx.base_ref):
            return "PR 不属于当前方案工作区的固定分支，拒绝切换。"
        payload.update(pr_number=target[1].number, pr_head_sha=pull_head(target[0])[1])
        if state is not None:
            state.refs = pull_refs(target[0])
    elif target is not None and ctx.pulls is not None:
        if state is not None:
            if context := current_turn():
                context.binding_failed = True
            state.refs = None
        result = await ctx.pulls.sync_workspace(target[0], target[1].id)
        if not result.ok:
            return result.message
        payload.update(
            pr_number=target[1].number,
            pr_head_sha=pull_head(target[0])[1],
            local_head_sha=result.local_head_sha,
        )
        if state is not None:
            state.refs = pull_refs(target[0])
    if state is not None:
        _set_task(ctx, payload)
        if target is None:
            state.refs = None
    return payload


async def _update_task_branches(
    ctx: WorkTaskContext,
    current: _CurrentTask,
    *,
    base_ref: str,
    branch: str | None = None,
) -> _CurrentTask:
    async with ctx.database.session() as db:
        task = await dao.update_work_task(
            db,
            session=ctx.session,
            session_repo_id=ctx.session_repo_id,
            plan_id=ctx.plan_id,
            task_id=current[0].id,
            branch=branch,
            base_ref=base_ref,
        )
        if task is None:
            return current
        return task, await dao.submissions_for(db, task.id, task.session_repo_id)


async def _repair_base_ref_from_submission(
    ctx: WorkTaskContext,
    current: _CurrentTask,
    proposed_base: str,
) -> _CurrentTask | str:
    task, submissions = current
    branch = (task.branch or "").strip()
    base = (task.base_ref or "").strip()
    if not submissions or not branch or (base and base != branch):
        return current
    # Use the latest pushed submission to recover a missing or self-referential base.
    repair_base = (submissions[-1].base_ref or "").strip()
    if not repair_base or repair_base == branch:
        return current
    if proposed_base and proposed_base != repair_base:
        return (
            f"任务 #{task.id} 的 base_ref 与最新 submission 冲突："
            f"调用方给 {proposed_base!r}，submission 是 {repair_base!r}。"
        )
    return await _update_task_branches(ctx, current, base_ref=repair_base)


async def _resume_current_task(
    ctx: WorkTaskContext,
    state: PrState | None,
    current: _CurrentTask,
    *,
    base_ref: str,
    pr_number: int | None,
) -> dict | str:
    task = current[0]
    if task.pull_request_id is None:
        if pr_number is not None:
            return "当前已有进行中的任务，请先核对它与指定 PR 的关系。"
        repaired = await _repair_base_ref_from_submission(ctx, current, base_ref.strip())
        if isinstance(repaired, str):
            return repaired
        return await _bind(ctx, state, _task_payload(repaired), None)

    target = await _lookup_linked_pull(ctx, task.pull_request_id, pr_number=pr_number)
    raw, pull = target
    if pull.state in _TERMINAL_PULL_STATES:
        await _candidates(ctx)  # Reconcile the task status from the refreshed local PR mirror.
        return f"PR #{pull.number} 已合并或关闭，无法继续修改这份 PR。"
    branch, destination = _pull_branches(raw)
    if ctx.branch is not None and (branch, destination) != (ctx.branch, ctx.base_ref):
        return "PR 已偏离方案工作区的固定分支，拒绝续接。"
    if (task.branch, task.base_ref) != (branch, destination):
        current = await _update_task_branches(ctx, current, branch=branch, base_ref=destination)
    return await _bind(ctx, state, _task_payload(current), target)


async def _refresh_current_task_for_new(
    ctx: WorkTaskContext,
    current: WorkTaskRepository,
) -> list[WorkTaskRepository]:
    pull_id = current.pull_request_id
    if pull_id is None or ctx.pulls is None:
        return [current]
    _, pull = await _lookup_linked_pull(ctx, pull_id)
    if pull.state in _TERMINAL_PULL_STATES:
        return await _candidates(ctx)
    return [current]


async def _create_and_bind_task(
    ctx: WorkTaskContext,
    state: PrState | None,
    *,
    requirement: str,
    title: str,
    base_ref: str = "",
    target: _PullTarget | None = None,
) -> dict | str:
    branch = ctx.branch or ""
    resolved_base = ctx.base_ref or base_ref.strip()
    resolved_title = title.strip()
    pull_request_id = None
    status = "active"
    if target is not None:
        raw, pull = target
        branch, resolved_base = _pull_branches(raw)
        resolved_title = resolved_title or pull.title
        pull_request_id = pull.id
        status = "pr_open"

    async with ctx.database.session() as db:
        if ctx.plan_id is not None:
            await db.get(Plan, ctx.plan_id, with_for_update=True)
        else:
            await db.get(SessionRepository, ctx.session_repo_id, with_for_update=True)
        if ctx.plan_id is None and target is None:
            ctx.check_plain_task()
        existing = await _repository_tasks(db, ctx)
        if len(existing) > 1:
            return _task_choices(existing)
        if existing:
            return f"当前仓库已有进行中的任务 #{existing[0].id}。请重新确认这次需求与该任务的关系。"
        task = await dao.create_work_task(
            db,
            session=ctx.session,
            session_repo_id=ctx.session_repo_id,
            plan_id=ctx.plan_id,
            title=resolved_title or requirement[:80],
            requirement_summary=requirement,
            base_ref=resolved_base,
            branch=branch,
            pull_request_id=pull_request_id,
            status=status,
        )
        payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id, task.session_repo_id))
    return await _bind(ctx, state, payload, target)


async def _resume_pull_without_task(
    ctx: WorkTaskContext,
    state: PrState | None,
    *,
    pr_number: int | None,
    requirement: str,
    title: str,
) -> dict | str:
    if pr_number is None:
        return '当前没有可续接的活跃任务。请指定 PR 编号，或用 relation="new" 开始新任务。'
    if ctx.pulls is None:
        return "当前工作区无法查询指定 PR。"
    target = await ctx.pulls.lookup(pr_number)
    if target[1].state != "open":
        return f"PR #{pr_number} 已合并或关闭，无法继续修改这份 PR。"
    return await _create_and_bind_task(
        ctx, state, requirement=requirement, title=title, target=target
    )


class OpenWorkTaskTarget(BaseModel):
    """The business object selected by ``openWorkTask``."""

    task_id: int | None = Field(default=None, gt=0, description="已有工作任务编号。")
    plan_id: int | None = Field(default=None, gt=0, description="方案编号。")
    pr_number: int | None = Field(default=None, gt=0, description="PR 编号。")
    session_repo_id: int | None = Field(default=None, gt=0, description="会话仓库绑定 ID。")
    review_id: int | None = Field(default=None, gt=0, description="本地审查编号。")
    title: str = Field(default="", description="新建任务标题，可省略。")
    base_ref: str = Field(default="", description="明确指定的新任务基线分支，可省略。")

    @model_validator(mode="after")
    def validate_target(self) -> OpenWorkTaskTarget:
        if self.task_id is not None and (self.plan_id is not None or self.pr_number is not None):
            raise ValueError("指定 task_id 时不能同时指定 plan_id 或 pr_number。")
        if self.plan_id is not None and self.pr_number is not None:
            raise ValueError("target 只能指定一个 plan_id 或 pr_number。")
        return self


class OpenWorkTaskArgs(BaseModel):
    model_config = ConfigDict(extra="allow")

    target: OpenWorkTaskTarget
    action: WorkAction = Field(description="对目标执行的操作。")
    requirement: str = Field(default="", description="新建或修复任务的需求范围，可按需提供。")
    # Deprecated compatibility input for old graph calls. New callers should use action=document.
    change_kind: ChangeKind | None = Field(
        default=None,
        description="兼容旧调用的改动类型，新调用请通过 action 表达文档任务。",
        deprecated=True,
    )
    operation: TaskOperation | None = Field(
        default=None,
        description=(
            "首次实施或用户已确认重试 failed 方案用 execute，按 task_id 续接也一样。"
            "resume 仅续跑未失败的方案。仅验收用 verify，交付用 deliver。修复已完成审查用 repair，沿用 task_id 对应的原工作区。"
            "新调用请通过 action 表达。"
        ),
        deprecated=True,
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_arguments(cls, values: Any) -> Any:
        """Accept old checkpoints and direct callers while exposing only the new schema."""
        if not isinstance(values, dict):
            return values
        if "target" in values:
            # Legacy fields must never override the action of a structured call.
            return {k: v for k, v in values.items() if k not in {"operation", "relation", "change_kind"}}
        legacy = dict(values)
        target = {
            key: legacy.pop(key)
            for key in ("task_id", "plan_id", "pr_number", "session_repo_id", "review_id", "title", "base_ref")
            if key in legacy and legacy[key] is not None
        }
        operation = legacy.pop("operation", "verify")
        relation = legacy.pop("relation", None)
        change_kind = legacy.pop("change_kind", "code")
        action = operation
        if operation == "execute" and change_kind == "documentation":
            action = "document"
        if operation == "execute" and target.get("pr_number") is not None:
            action = "fix_pr"
        legacy["target"] = target
        legacy["action"] = action
        legacy["requirement"] = legacy.pop("requirement_summary", legacy.pop("requirement", ""))
        legacy["relation"] = relation
        legacy["change_kind"] = change_kind
        legacy["operation"] = operation
        return legacy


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


async def open_repository_task(
    ctx: WorkTaskContext,
    state: PrState | None,
    *,
    relation: TASK_RELATION,
    requirement: str,
    title: str,
    base_ref: str,
    task_id: int | None = None,
    pr_number: int | None = None,
    change_kind: ChangeKind = "code",
) -> dict | str:
    """Resolve a repository task once, outside the graph's interrupt replay."""
    if ctx.plan_id is None and task_id is None and pr_number is None:
        ctx.check_plain_task()
        if relation != "same" and change_kind == "code":
            return PLAN_REQUIRED_MESSAGE
    tasks = await _candidates(ctx, pr_number=pr_number)
    selected_id = (
        task_id
        if task_id is not None
        else (ctx.task.task_id if ctx.task and relation == "same" else None)
    )
    if selected_id is not None:
        tasks = [task for task in tasks if task.id == selected_id]
        if not tasks:
            return f"当前工作区没有匹配的活跃任务 #{selected_id}。"
    if len(tasks) > 1:
        return _task_choices(tasks)
    current = await _with_submissions(ctx, tasks[0]) if tasks else None
    if (turn := current_turn()) and turn.plan.confirmed_plan_id is not None and ctx.plan_id is None:
        return "本轮尚未绑定方案工作区，请按方案编号重新进入执行。"
    if ctx.branch is not None:
        if base_ref.strip() and base_ref.strip() != ctx.base_ref:
            return "base_ref 与方案工作区固定的目标分支不一致。"
        if current is None and pr_number is not None:
            return "不能把其他任务的 PR 绑定到本方案；只能续接本方案已经绑定的 PR。"
        if current is not None and (current[0].branch, current[0].base_ref) != (
            ctx.branch,
            ctx.base_ref,
        ):
            return "任务分支与方案工作区不一致，拒绝绑定。"
    if pr_number is not None and (pr_number <= 0 or relation != "same"):
        return '续接指定 PR 时，请传入正整数编号并使用 relation="same"。'
    try:
        if current is not None:
            if (
                relation == "same"
                and ctx.bind_worktree
                and ctx.branch is None
                and current[0].pull_request_id is not None
            ):
                return "该任务已关联 PR，请使用 pr_number 绑定对应的 PR 工作区。"
            if ctx.branch is not None and ctx.task and ctx.task.task_id == current[0].id:
                # The router has already bound the exact target before agent construction.
                return await _resume_current_task(
                    ctx,
                    state,
                    current,
                    base_ref=base_ref,
                    pr_number=pr_number,
                )
            if relation == "same":
                return await _resume_current_task(
                    ctx,
                    state,
                    current,
                    base_ref=base_ref,
                    pr_number=pr_number,
                )
            if relation == "unclear":
                return (
                    f"当前已有任务 #{current[0].id}。先确认这次需求是继续当前任务，"
                    "还是一个需要等当前任务合并后再开始的新任务。"
                )
            remaining = await _refresh_current_task_for_new(ctx, current[0])
            if len(remaining) > 1:
                return _task_choices(remaining)
            if remaining:
                task = remaining[0]
                return (
                    f"当前任务 #{task.id} 尚未结束"
                    f"（状态 {task.status}，分支 {task.branch or '-'}）。"
                    "当前工作区不能开始新的写代码任务；请先完成当前任务、创建并合并 PR。"
                    "问答或新任务方案仍可继续。"
                )
        if relation == "same":
            return await _resume_pull_without_task(
                ctx,
                state,
                pr_number=pr_number,
                requirement=requirement,
                title=title,
            )
        return await _create_and_bind_task(
            ctx,
            state,
            requirement=requirement,
            title=title,
            base_ref=base_ref,
        )
    except PrLookupError as exc:
        return str(exc)


def build_work_task_tools(ctx: WorkTaskContext) -> list[BaseTool]:
    def snapshot() -> WorkTaskContext | None:
        return ctx.active()

    @tool
    async def getActiveWorkTask() -> str:
        """Read the active task or list candidates when the current repository has several."""
        active = snapshot()
        if active is None:
            return "当前轮次未绑定目标仓库，无法读取工作任务。"
        if active.needs_repository:
            return "请先指定会话仓库。"
        tasks = await _candidates(active)
        tasks = [task for task in tasks if active.matches(task.id)]
        if not tasks:
            return "当前没有进行中的代码任务。"
        if len(tasks) > 1:
            return _task_choices(tasks)
        return _json(_task_payload(await _with_submissions(active, tasks[0])))

    @tool(args_schema=OpenWorkTaskArgs)
    async def openWorkTask(
        target: OpenWorkTaskTarget,
        action: WorkAction,
        requirement: str = "",
        runtime: ToolRuntime = None,
        **_legacy: Any,
    ) -> str:
        """Bind this turn to its repository work target before PR operations, task updates or coder delegation.

        For an existing active task use ``same``. For a new request use ``new``;
        a linked PR is refreshed before deciding whether that task has ended.
        To continue a particular PR without an active task, pass its number and
        ``same``. For a bound PR, ``pr_head_sha`` is the verified remote head and
        ``local_head_sha`` is the checked-out commit, which may be ahead.
        """
        turn = current_turn()
        direct = turn is not None and turn.binding_service is not None

        def invalid_target(reason: str) -> str:
            if direct:
                turn.binding_failed = True
                return turn.target_scope.error("INVALID_TARGET", reason)
            return reason

        active = snapshot()
        if active is None:
            return invalid_target("当前轮次未绑定目标仓库，无法打开工作任务。")
        ctx = active
        requirement = requirement.strip()
        task_id = target.task_id
        plan_id = target.plan_id
        pr_number = target.pr_number
        session_repo_id = target.session_repo_id
        review_id = target.review_id
        title = target.title
        base_ref = target.base_ref
        operation: TaskOperation = "execute" if action in {"execute", "retry", "fix_pr", "document"} else action
        relation: TASK_RELATION = "same" if any((task_id, plan_id, pr_number, review_id)) else "new"
        change_kind: ChangeKind = "documentation" if action == "document" else "code"
        if _legacy.get("operation") is not None and _legacy.get("relation") in {"same", "new", "unclear"}:
            relation = _legacy["relation"]
        if _legacy.get("change_kind") == "git" and _legacy.get("operation") == "execute" and action == "execute":
            change_kind = "git"
        if action == "repair":
            relation = "same"
        if action in {"execute", "retry"} and plan_id is not None:
            relation = "same"
        if action == "verify" and not requirement:
            requirement = "核验当前目标工作区"
        if action == "document" and not requirement:
            return invalid_target("创建文档任务失败：requirement 不能为空。")
        state = current_pr()
        if (operation == "repair" or review_id is not None) and (
            not ctx.bind_worktree or ctx.repository_only or operation != "repair" or relation != "same" or pr_number
        ):
            return invalid_target("审查修复须在主控中用 relation=same、operation=repair 和原 task_id 绑定；不要同时传 PR 编号。")
        if task_id is not None and (
            relation != "same" or plan_id is not None or pr_number is not None
        ):
            return invalid_target('指定 task_id 时请使用 relation="same"，并省略方案和 PR 编号。')
        if task_id is not None and not ctx.matches(task_id):
            if direct:
                turn.binding_failed = True
                return turn.target_scope.error("TARGET_MISMATCH", "本轮已绑定其他任务，请沿用当前任务。")
            return invalid_target("本轮已绑定其他任务，请沿用当前任务。")
        if ctx.repository_only and (
            session_repo_id is None
            or any(value is not None for value in (plan_id, pr_number, task_id))
        ):
            return invalid_target("请只指定本轮要查看的会话仓库 ID。")
        if ctx.needs_repository and all(
            value is None for value in (plan_id, pr_number, session_repo_id, task_id, review_id)
        ):
            return invalid_target("请明确指定本轮的方案、PR 或会话仓库 ID。")
        if turn and turn.plan.awaiting_confirmation_id is not None and operation in {"execute", "resume"}:
            turn.binding_failed = True
            return turn.target_scope.error(
                "PLAN_AWAITING_CONFIRMATION",
                f"方案 #{turn.plan.awaiting_confirmation_id} 等待用户确认，本轮不能通过重新绑定开始实施。",
            )
        if (not ctx.repository_only and not any((task_id, plan_id, pr_number, review_id))
                and relation != "same" and operation != "verify" and change_kind == "code"):
            if turn:
                turn.binding_failed = True
                return turn.target_scope.error("PLAN_REQUIRED", PLAN_REQUIRED_MESSAGE)
            return PLAN_REQUIRED_MESSAGE
        if ctx.bind_worktree or direct:
            if pr_number is not None and session_repo_id is None and ctx.task is None:
                return invalid_target("PR 编号只在仓库内唯一，请同时指定会话仓库绑定 ID。")
            if session_repo_id is None and ctx.task is not None and (pr_number is not None or all(
                value is None for value in (task_id, plan_id)
            )):
                session_repo_id = ctx.session_repo_id
            if plan_id is not None and (plan_id <= 0 or pr_number is not None):
                return invalid_target("请指定一个正整数方案编号，不要同时指定方案和 PR。")
            if pr_number is not None and (pr_number <= 0 or relation != "same"):
                return invalid_target('续接指定 PR 时，请传入正整数编号并使用 relation="same"。')
            values = {
                "kind": WORK_TARGET_INTERRUPT,
                **({"review_id": review_id} if review_id is not None else {}),
                "plan_id": plan_id,
                "pr_number": pr_number,
                "task_id": task_id,
                "session_repo_id": session_repo_id,
                "operation": operation,
                "requirement": requirement,
                "relation": None if ctx.repository_only else relation,
                "title": title,
                "base_ref": base_ref.strip(),
                "change_kind": change_kind,
                "action": action,
            }
            if direct:
                from ai_coding_harness.tools.context import get_redact_terms

                return await turn.binding_service.bind_tool(
                    turn, values, call_id=getattr(runtime, "tool_call_id", None), terms=get_redact_terms(),
                )
            # Existing checkpoints still consume their original interrupt.
            result = interrupt(values)
            return result if isinstance(result, str) else _json(result)
        turn = current_turn()
        if turn:
            # A retry without a PR number may only reuse the exact PR selected before sync failed.
            if relation == "same" and task_id is None and plan_id is None and pr_number is None:
                pr_number = turn.target_scope.pr_number
            try:
                await select_target(
                    ctx.database, ctx.session, turn.target_scope,
                    task_id=task_id, plan_id=plan_id, pr_number=pr_number,
                    session_repo_id=session_repo_id or ctx.session_repo_id, operation=operation,
                )
            except BindingError as exc:
                turn.binding_failed = True
                return turn.target_scope.error(exc.code, str(exc))
        if session_repo_id is not None and session_repo_id != ctx.session_repo_id:
            return "目标仓库与本轮工作区不一致。"
        if plan_id is not None:
            if plan_id <= 0 or pr_number is not None:
                return "请指定一个正整数方案编号，不要同时指定方案和 PR。"
            if plan_id != ctx.plan_id:
                return "该方案未绑定到本轮工作区，不能在当前目录执行或交付。"
        result = await open_repository_task(
            ctx,
            state,
            relation=relation,
            requirement=requirement,
            title=title,
            base_ref=base_ref,
            task_id=task_id,
            pr_number=pr_number,
            change_kind=change_kind,
        )
        if turn and isinstance(result, str) and any((task_id, plan_id, pr_number)):
            turn.binding_failed = True
            return turn.target_scope.error("BINDING_FAILED", result)
        if turn and not isinstance(result, str):
            turn.target_scope.failure = None
        return result if isinstance(result, str) else _json(result)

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
        if not ctx.matches(task_id):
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

    return [getActiveWorkTask, openWorkTask, recordTaskSubmission, updateWorkTask, closeWorkTask]


__all__ = ["WorkTaskContext", "build_work_task_tools"]
