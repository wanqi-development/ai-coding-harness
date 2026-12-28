"""Planner draft tools and the coder's small, version-pinned execution interface."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4

from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, tool
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.agent.plan_scheduler import Schedule, schedule
from ai_coding_harness.agent.turn_context import current_plan, current_task, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.core.interrupts import InterruptKind
from ai_coding_harness.core.tool_errors import invalid_arguments, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.dao.plan_conflicts import count_overlapping_plans, count_plan_overlaps
from ai_coding_harness.db.dao.plan_repositories import (
    list_plan_repository_ids,
    sync_plan_repositories,
)
from ai_coding_harness.db.dao.session_repositories import list_bindings
from ai_coding_harness.db.models import AgentSession, Plan, PlanCheckout, PlanStep, TurnInterrupt
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage
from ai_coding_harness.server.pull_tracking import needs_pull_check, refresh_task_pulls
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.tools.context import get_configurable, get_thread_id

logger = logging.getLogger(__name__)

def notify_plan_changed(plan_id, record_id=None):
    """Call after the write transaction exits, including subagent and resumed calls."""
    turn = current_turn()
    events = turn.events if turn else get_configurable("turn_events")
    if events is not None:
        events.plan_changed(plan_id, record_id)


DRAFT_TOOLS = ("listPlanRepositories", "create_plan", "get_plan", "updatePlanStatus")
PLANNER_TOOLS = (*DRAFT_TOOLS, "deletePlan")
_RESUMABLE_PLAN_STATUSES = ("pending", "failed", "executing")
_REPLACEABLE_PLAN_STATUSES = (*_RESUMABLE_PLAN_STATUSES, structured.AWAITING_CONFIRMATION)


class StepOutline(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    step_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    goal: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    read_scope: list[str] = Field(default_factory=list)
    write_scope: list[str] = Field(
        default_factory=list, description="相对于步骤目标仓库的写入文件或目录。",
    )
    session_repo_id: int | None = Field(
        default=None, gt=0, description="目标仓库的会话绑定 ID；多仓会话必须指定。",
    )


class StepRevision(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    step_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$", description="原步骤 ID。")
    goal: str | None = Field(default=None, min_length=1, description="新目标，省略则保留。")
    depends_on: list[str] | None = Field(default=None, description="完整的新依赖 ID 列表，空列表清空依赖。")
    read_scope: list[str] | None = Field(default=None, description="需要稳定读取的仓库相对路径。")
    write_scope: list[str] | None = Field(default=None, description="完整的新写入范围，空列表清空范围。")
    session_repo_id: int | None = Field(
        default=None, gt=0, description="新目标仓库的会话绑定 ID；省略则保留。",
    )
    content_md: Annotated[str, StringConstraints(strip_whitespace=False)] | None = Field(
        default=None, min_length=1, description="新 Markdown 正文，省略则保留。",
    )
    done_criteria: list[str] | None = Field(default=None, min_length=1, description="完整的新验收标准，省略则保留。")


class CreatePlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int | None = Field(default=None, gt=0, description="修订时必传原方案编号。仅创建独立新草稿时省略。")
    title: str | None = Field(default=None, min_length=1, description="方案标题，创建时必填。")
    content: str | None = Field(default=None, min_length=1, description="方案全局正文，创建时必填。")
    steps: list[StepRevision] | None = Field(default=None, description="按步骤 ID 新增或更新目标、依赖、写入范围、正文和验收标准。")
    summary: str | None = Field(default=None, min_length=1, max_length=500, description="主控可见的目标与关键约束概要。")
    max_parallelism: int | None = Field(default=None, ge=1, description="可选的方案并发上限，不能扩大系统额度。")
    parallel_execution: bool | None = Field(default=None, description="是否允许独立步骤并行。省略时沿用原设置，新建默认关闭。")
    remove_step_ids: list[str] | None = Field(default=None, description="仅草稿可显式删除指定步骤。")


PlanAction = Literal["publish", "confirm", "start", "retry", "complete", "fail"]


class PlanStatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="目标方案编号。")
    action: PlanAction = Field(description="发布、用户授权后确认、开始实施、重试失败方案、完成或失败。确认和重试后为 pending。")
    replaces_plan_id: int | None = Field(default=None, gt=0, description="仅发布时可传。用户明确要求替代旧方案时指定其编号，需弹窗确认。修订原方案时禁止传入。")

    @model_validator(mode="before")
    @classmethod
    def exclude_injected_runtime(cls, values):
        # ToolNode supplies ToolRuntime before validation and reinjects it on invocation.
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {k: v for k, v in values.items() if k != "runtime"}
        return values


class GetPlanDeliveryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="要查询交付状态的方案编号。")


class CriterionEvidence(BaseModel):
    criterion: int = Field(ge=1, description="验收标准编号，从 1 开始")
    observation: str = Field(min_length=1, description="实际检查与通过的证据")


class AdjustStepArgs(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    plan_id: int = Field(gt=0)
    step_id: str = Field(min_length=1)
    expected_version: str = Field(description="最新步骤目录中的 version。")
    reason: str = Field(min_length=1, max_length=500)
    depends_on: list[str] | None = None
    write_scope: list[str] | None = None
    read_scope: list[str] | None = None


class RecordPlanStepArgs(BaseModel):
    commit_sha: str | None = Field(
        default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        description="步骤验证通过后的本地提交 SHA，done 时提供并同时列入产物。历史调用可省略。",
    )
    requires_replan: bool = Field(
        default=False, description="仅 failed 可用。已确认方案有误且当前步骤无法通过重试解决时设为 true，并说明原因。",
    )
    execution_token: str | None = Field(default=None, description="完成或失败时回传执行令牌。恢复时可省略，也可传回原令牌用于验证。")
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="本轮绑定的方案编号。")
    step_id: str = Field(min_length=1, description="要回写的方案步骤 ID。")
    status: Literal["running", "resume", "done", "failed"] = Field(description="running 领取待执行步骤，resume 恢复已领取步骤，done/failed 回写结果。")
    checks: list[CriterionEvidence] | None = Field(default=None, description="验收证据。完成步骤时按验收标准逐项填写。")
    artifacts: list[str] | None = Field(default=None, description="可查证的产物引用，例如仓库路径或提交 SHA。")
    failure_reason: str | None = Field(default=None, description="失败步骤的具体原因，标记 failed 时必填。")


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _validate_write_scope(step: StepOutline) -> None:
    if step.read_scope and not structured.scope_paths(step.read_scope):
        raise ValueError(f"步骤 {step.step_id} 的读取范围无效。")
    for path in step.write_scope:
        if not structured.scope_paths([path]):
            raise ValueError(
                f"步骤 {step.step_id} 的写入范围 {path!r} 无效，必须是仓库相对文件或目录路径，不能包含通配符。"
            )


def _revision_fields(step: StepRevision) -> dict:
    fields = step.model_dump(exclude={"step_id"}, exclude_none=True)
    if step.content_md is not None and not step.content_md.strip():
        raise ValueError(f"步骤 {step.step_id} 的正文不能留空。")
    if step.done_criteria is not None:
        criteria = [criterion.strip() for criterion in step.done_criteria]
        if any(not criterion for criterion in criteria):
            raise ValueError(f"步骤 {step.step_id} 的验收标准不能包含空项。")
        fields["done_criteria"] = criteria
    return fields


def _apply_step_revisions(
    db: AsyncSession,
    plan: Plan,
    rows: list[PlanStep],
    patches: dict[str, dict],
    removed: set[str],
) -> list[str]:
    existing = {row.step_id: row for row in rows}
    if missing := removed - existing.keys():
        raise ValueError(f"方案不存在这些步骤：{', '.join(sorted(missing))}。")
    if plan.status != "draft":
        if running := [row.step_id for row in rows if row.status == "running"]:
            raise ValueError(f"方案仍有 running 步骤：{', '.join(running)}。")
        if unknown := patches.keys() - existing.keys():
            raise ValueError(f"已确认方案只能修改现有步骤：{', '.join(sorted(unknown))}。")
        if protected := [key for key in patches if existing[key].status not in ("pending", "failed")]:
            raise ValueError(f"只能修订 pending 或 failed 步骤：{', '.join(protected)}。")

    outline = {
        row.step_id: StepOutline(
            step_id=row.step_id, goal=row.goal, depends_on=row.depends_on, write_scope=row.write_scope,
            session_repo_id=row.session_repo_id, read_scope=row.read_scope or [],
        )
        for row in rows if row.step_id not in removed
    }
    for step_id, fields in patches.items():
        structural = {name: value for name, value in fields.items() if name in StepOutline.model_fields}
        previous = outline.get(step_id)
        if previous is None:
            if "goal" not in structural:
                raise ValueError(f"新增步骤 {step_id} 需要填写目标 goal。")
            candidate = StepOutline(step_id=step_id, **structural)
        else:
            candidate = previous.model_copy(update=structural)
        if previous is None or (candidate.write_scope, candidate.read_scope) != (previous.write_scope, previous.read_scope):
            _validate_write_scope(candidate)
        outline[step_id] = candidate
    if outline:
        structured.validate_dependencies({key: step.depends_on for key, step in outline.items()})

    position = rows[-1].position if rows else 0
    updated = []
    for step_id, fields in patches.items():
        row = existing.get(step_id)
        if row is None:
            position += 1
            db.add(PlanStep(
                plan_id=plan.id, position=position,
                content_md=fields.get("content_md"), done_criteria=fields.get("done_criteria", []),
                **outline[step_id].model_dump(),
            ))
        else:
            changed = {name: value for name, value in fields.items() if getattr(row, name) != value}
            if not changed:
                continue
            for name, value in changed.items():
                setattr(row, name, value)
        updated.append(step_id)
    return updated


async def _check_repository_order(db: AsyncSession, plan: Plan, rows: list[PlanStep]) -> None:
    order = await list_plan_repository_ids(db, session_id=plan.session_id, plan_id=plan.id)
    if order:
        positions = {row.step_id: order.index(row.session_repo_id) for row in rows}
        if any(positions[parent] > positions[row.step_id] for row in rows for parent in row.depends_on):
            raise ValueError("依赖与既定仓库交付顺序冲突。")


def _schedule(plan: Plan, index: list[dict], settings: Settings, binding: int | None) -> Schedule:
    limit = min(settings.plan_max_parallelism, plan.max_parallelism or settings.plan_max_parallelism)
    return schedule(index, limit=limit if plan.parallel_execution else 1,
                    max_retries=(settings.plan_step_max_failures - 1), binding=binding)


async def _refresh_execution(
    db: AsyncSession, plan: Plan, settings: Settings, binding: int | None,
) -> None:
    """Re-evaluate after changing results or dependencies under the same plan lock."""
    await db.flush()
    decision = _schedule(plan, await structured.step_index(db, plan.id), settings, binding)
    if decision.stalled:
        plan.status = "failed"
        plan.finished_at = datetime.now(UTC)


def _version(plan: Plan) -> str:
    # PostgreSQL may return a different session timezone than the original writer.
    return plan.updated_at.astimezone(UTC).isoformat()


def _claim_identity(step: PlanStep) -> dict:
    saved = (step.evidence or {}).get("claim")
    return saved if isinstance(saved, dict) else {}


async def can_resume_step(
    db: AsyncSession, step: PlanStep, bound: TaskContext | None, *, session_id: int,
) -> bool:
    """Check the workspace and, when stored, the identity of the claiming task."""
    if (
        bound is None or bound.plan_read_only
        or bound.session_id != session_id or bound.plan_id != step.plan_id
    ):
        return False
    owner = _claim_identity(step).get("task_id")
    if owner is not None and owner != bound.task_id:
        return False
    if step.session_repo_id is not None:
        return step.session_repo_id == bound.session_repo_id
    targets = await list_plan_repository_ids(db, session_id=session_id, plan_id=step.plan_id)
    return list(targets) == [bound.session_repo_id]


async def format_manifest(db, plan: Plan, *, settings: Settings) -> str:
    index = await structured.step_index(db, plan.id)
    bound = current_task()
    binding = bound.session_repo_id if bound and bound.plan_id == plan.id else None
    decision = _schedule(plan, index, settings, binding)
    for step in index:
        if not step["requires_replan"]:
            step.pop("requires_replan")
        step["schedule_state"] = decision.states[step["step_id"]]
        step["read_scope"] = step["read_scope"] or []
    return _json({
        "plan_id": plan.id, "version": _version(plan),
        "status": plan.status, "title": plan.title, "summary": plan.summary or plan.title,
        "parallel_execution": plan.parallel_execution, "max_parallelism": decision.limit,
        "max_step_retries": (settings.plan_step_max_failures - 1),
        "steps": index,
        "missing": await structured.missing_step_details(db, plan.id),
        "ready": decision.ready, "retryable": decision.retryable,
    })


def build_list_plan_repositories_tool(session: Session) -> BaseTool:
    @tool
    async def listPlanRepositories() -> str:
        """列出本会话仓库。工作区目录用 repository_id，方案步骤归属用 session_repo_id。"""
        return _json({"repositories": [{
            "session_repo_id": binding.id, "full_name": binding.full_name,
            "repository_id": binding.repository_id, "checkout_subdir": binding.checkout_subdir,
            "url": binding.url, "platform": binding.platform,
        } for binding in session.repositories.values()]})

    return listPlanRepositories


def build_structured_plan_tools(
    database: Database, session: Session, settings: Settings, *, can_publish: bool, can_adjust: bool = False
) -> list[BaseTool]:
    def resolve_target(bindings, binding_id, step_id):
        if binding_id is not None:
            if not any(binding.id == binding_id for binding in bindings):
                raise ValueError(f"步骤 {step_id} 指定的仓库不属于本会话。")
            return binding_id
        if bindings:
            raise ValueError(f"步骤 {step_id} 必须指定 session_repo_id，不能隐式选择仓库。")
        return None  # Older repository-less plan records have no checkout to bind.

    @tool(args_schema=CreatePlanArgs)
    async def create_plan(
        plan_id: int | None = None, title: str | None = None, content: str | None = None,
        steps: list[StepRevision] | None = None, parallel_execution: bool | None = None,
        remove_step_ids: list[str] | None = None, summary: str | None = None, max_parallelism: int | None = None,
    ) -> str:
        """创建或保存草稿，或按原编号修订待确认、待执行、执行中或失败的方案。修订前须等运行中的步骤结束。"""
        if summary is not None and not summary.strip():
            return tool_error("INVALID_PLAN", "方案概要不能留空。")
        if (title is not None and not title.strip()) or (content is not None and not content.strip()):
            return tool_error("INVALID_PLAN", "方案标题和全局说明不能留空。")
        if plan_id is None and (title is None or content is None):
            return tool_error("INVALID_PLAN", "创建草稿需要标题和全局说明。")
        steps = steps or []
        removed = set(remove_step_ids or [])
        ids = {step.step_id for step in steps}
        if len(ids) != len(steps) or len(removed) != len(remove_step_ids or []):
            return tool_error("INVALID_PLAN", "步骤 ID 重复。")
        if ids & removed:
            return tool_error("INVALID_PLAN", "同一步骤不能同时修改和移除。")

        state = current_plan()
        try:
            patches = {step.step_id: _revision_fields(step) for step in steps}
            async with database.session() as db:
                await db.scalar(select(AgentSession.id).where(
                    AgentSession.id == session.db_id,
                ).with_for_update())
                if plan_id is None:
                    plan = Plan(
                        session_id=session.db_id,
                        title=title, content=content, parallel_execution=bool(parallel_execution),
                        format_version=structured.STRUCTURED_FORMAT, status="draft",
                    )
                    db.add(plan)
                    await db.flush()
                    rows = []
                else:
                    if not await structured.lock_structured_plan(
                        db, session_id=session.db_id, plan_id=plan_id,
                        statuses=("draft", *_REPLACEABLE_PLAN_STATUSES), touch=False,
                    ):
                        return tool_error("INVALID_PLAN", "仅可保存本会话草稿或修正待确认、待执行、执行中或失败的方案。")
                    plan = await db.get(Plan, plan_id)
                    rows = await structured.list_plan_steps(db, plan_id)

                repairing = plan.status != "draft"
                bound = current_task()
                if repairing and bound and (
                    bound.plan_read_only or bound.session_id != session.db_id or bound.plan_id not in (None, plan.id)
                ):
                    raise ValueError("当前任务不允许修正该方案。")
                if repairing and state is not None and state.confirmed_plan_id not in (None, plan.id):
                    raise ValueError("修正方案编号与本轮已获授权的方案编号不一致。")
                if repairing and removed:
                    raise ValueError("已发布方案只能修改已有的失败或待执行步骤。")

                plan_fields = {key: value for key, value in (
                    ("summary", summary), ("max_parallelism", max_parallelism),
                    ("title", title), ("content", content), ("parallel_execution", parallel_execution),
                ) if value is not None and getattr(plan, key) != value}
                if "content" in plan_fields and summary is None and plan.summary:
                    plan_fields["summary"] = None
                for key, value in plan_fields.items():
                    setattr(plan, key, value)
                bindings = await list_bindings(db, session.db_id)
                existing = {row.step_id: row for row in rows}
                for step_id, fields in patches.items():
                    if "session_repo_id" in fields or step_id not in existing:
                        fields["session_repo_id"] = resolve_target(bindings, fields.get("session_repo_id"), step_id)

                graph_changed = bool(removed) or any(
                    step_id not in existing or any(
                        key in fields and getattr(existing[step_id], key) != fields[key]
                        for key in ("session_repo_id", "depends_on")
                    )
                    for step_id, fields in patches.items()
                )
                pinned = repairing and graph_changed and await db.scalar(
                    select(PlanCheckout.plan_id).where(PlanCheckout.plan_id == plan.id).limit(1)
                ) is not None
                if pinned and any(
                    key in existing and "session_repo_id" in fields
                    and fields["session_repo_id"] != existing[key].session_repo_id
                    for key, fields in patches.items()
                ):
                    raise ValueError("已有工作区的方案不能通过修订切换步骤的目标仓库。")
                updated = _apply_step_revisions(db, plan, rows, patches, removed)
                for step_id in removed:
                    await db.delete(existing[step_id])
                if updated or removed or plan_fields:
                    plan.updated_at = datetime.now(UTC)
                reset = []
                if repairing:
                    if not updated and not plan_fields:
                        raise ValueError("方案没有实际变更，状态保持原样。")
                    now = datetime.now(UTC)
                    failures = [row for row in rows if row.status == "failed"]
                    # A global correction can unambiguously target a lone failure.
                    global_fix = not patches and "content" in plan_fields and len(failures) == 1
                    for row in failures:
                        if global_fix or row.step_id in updated:
                            structured.reset_failed_step(row, reset_at=now.isoformat())
                            reset.append(row.step_id)
                    if plan.status == "pending":
                        # The original confirmation covered the previous revision only.
                        plan.status = structured.AWAITING_CONFIRMATION
                    plan.parallel_validation = None
                await db.flush()
                current = await structured.list_plan_steps(db, plan.id)
                if graph_changed:
                    if pinned:
                        await _check_repository_order(db, plan, current)
                    else:
                        await sync_plan_repositories(db, plan=plan, steps=current, binding_ids={b.id for b in bindings})
                result = {
                    "plan_id": plan.id, "status": plan.status, "updated_steps": updated,
                    "reset_steps": reset, "removed_steps": sorted(removed),
                    "missing": [row.step_id for row in current if not row.content_md or not row.done_criteria],
                }
                if not repairing:
                    result.update(replaces_plan_id=plan.replaces_plan_id, updated_fields=list(plan_fields))
                overlap = await count_plan_overlaps(
                    db, plan_id=plan.id, session_id=session.db_id,
                    targets=((row.session_repo_id, row.write_scope) for row in current),
                )
                if overlap:
                    result["conflict_warning"] = f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核范围。"
        except ValueError as exc:
            return tool_error("INVALID_PLAN", str(exc))

        if repairing:
            notify_plan_changed(result["plan_id"])
        if repairing and state is not None:
            if result["status"] == structured.AWAITING_CONFIRMATION:
                state.published_for_confirmation(result["plan_id"])
            else:
                state.repaired(result["plan_id"], reset)
        return _json(result)

    async def request_replacement(plan_id: int, previous_id: int, call_id: str | None) -> TurnInterrupt | str:
        """Persist the exact pair before pausing. Never hold a transaction across interrupt()."""
        if previous_id == plan_id:
            return tool_error("PUBLISH_BLOCKED", "不能用方案替代它自己。")
        thread_id = get_thread_id()
        if not thread_id or not call_id:
            return tool_error("PUBLISH_BLOCKED", "替代方案需要用户确认。")
        identity = (thread_id, call_id, "replacePlan", previous_id, plan_id)
        request_hash = hashlib.sha256(repr(identity).encode()).hexdigest()
        async with database.session() as db:
            approval = await interrupts.find_request(
                db, session_id=session.db_id, kind=InterruptKind.PLAN_CLOSE,
                thread_id=thread_id, request_hash=request_hash,
            )
            if approval is None:
                draft = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
                previous = await dao.get_plan(db, session_id=session.db_id, plan_id=previous_id)
                if draft is None or draft.status != "draft" or draft.format_version != structured.STRUCTURED_FORMAT:
                    return tool_error("PUBLISH_BLOCKED", "未找到可发布的草稿。")
                if (previous is None or previous.format_version != structured.STRUCTURED_FORMAT
                        or previous.status not in _REPLACEABLE_PLAN_STATUSES):
                    return tool_error("PUBLISH_BLOCKED", "指定方案当前状态不支持替代。")
                if (await structured.progress(db, previous_id))["running"]:
                    return tool_error("PUBLISH_BLOCKED", "旧方案仍有运行中的步骤。")
                approval = await interrupts.create_request(
                    db, session_id=session.db_id, kind=InterruptKind.PLAN_CLOSE, thread_id=thread_id,
                    request_hash=request_hash, tool_call_id=call_id, action="replacePlan", risk="plan_replace",
                    options=[
                        {"id": "deny", "label": "保留原方案", "tone": "safe"},
                        {"id": "allow", "label": "确认替代原方案", "tone": "danger"},
                    ],
                    details={
                        "plan_id": previous_id, "plan_title": previous.title or "实施方案",
                        "reason": (
                            f"使用新方案 #{plan_id}「{draft.title}」替代原方案 #{previous_id}？"
                            "替代后原任务不能继续执行或交付，新方案不会自动继承原工作区、未提交代码和执行进度。"
                            "如果只需修订，请保留原方案。"
                        ),
                        "_previous_version": _version(previous), "_previous_status": previous.status,
                        "_draft_version": _version(draft), "_draft_id": plan_id,
                    },
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                )
            payload = interrupts.graph_payload(approval)
        if interrupt(payload) != {"approval_id": payload["approval_id"], "choice": "allow"}:
            return tool_error("PUBLISH_BLOCKED", f"已保留方案 #{previous_id}，草稿 #{plan_id} 未发布。")
        return approval

    async def publish_plan(plan_id: int, replaces_plan_id: int | None, call_id: str | None) -> str:
        """发布独立草稿供用户确认。仅当用户明确要求放弃旧方案时才传 replaces_plan_id。"""
        approval = None
        if replaces_plan_id is not None:
            approval = await request_replacement(plan_id, replaces_plan_id, call_id)
            if isinstance(approval, str):
                return approval
        published = False
        record_id = None
        async with database.session() as db:
            owner = await db.scalar(select(AgentSession.id).where(
                AgentSession.id == session.db_id, AgentSession.user_id == session.user_id,
            ).with_for_update())
            if owner is None:
                return tool_error("PLAN_NOT_FOUND", "未找到本会话的方案。")
            if not await structured.lock_structured_plan(
                db, session_id=session.db_id, plan_id=plan_id,
                statuses=("draft",) if approval else ("draft", structured.AWAITING_CONFIRMATION), touch=False,
            ):
                return tool_error("PUBLISH_BLOCKED", "未找到可发布的草稿。")
            plan = await db.get(Plan, plan_id)
            assert plan is not None
            if plan.status == "draft":
                rows = await structured.list_plan_steps(db, plan_id)
                missing = [
                    row.step_id for row in rows if not row.content_md or not row.done_criteria
                ]
                if missing:
                    return tool_error("PUBLISH_BLOCKED", f"仍缺正文或验收标准：{', '.join(missing)}。")
                try:
                    structured.validate_dependencies({row.step_id: row.depends_on for row in rows})
                    bindings = await list_bindings(db, session.db_id)
                    await sync_plan_repositories(db, plan=plan, steps=rows, binding_ids={b.id for b in bindings})
                except ValueError as exc:
                    return tool_error("INVALID_PLAN_DEPENDENCIES", str(exc))
                if approval is not None and replaces_plan_id is not None:
                    previous = await dao.get_plan(
                        db, session_id=session.db_id, plan_id=replaces_plan_id, for_update=True,
                    )
                    details = interrupts.details_for(approval)
                    if (
                        previous is None
                        or previous.format_version != structured.STRUCTURED_FORMAT
                        or previous.status not in _REPLACEABLE_PLAN_STATUSES
                        or details["plan_id"] != previous.id or details["_draft_id"] != plan.id
                        or details["_previous_status"] != previous.status
                        or details["_previous_version"] != _version(previous)
                        or details["_draft_version"] != _version(plan)
                    ):
                        return tool_error("PUBLISH_BLOCKED", "原方案或草稿已变化。")
                    running = await db.scalar(
                        select(PlanStep.step_id)
                        .where(
                            PlanStep.plan_id == replaces_plan_id,
                            PlanStep.status == "running",
                        )
                        .limit(1)
                    )
                    if running is not None:
                        return tool_error("PUBLISH_BLOCKED", f"替代方案仍有运行中的步骤 {running}。")
                    if not await interrupts.consume_decision(db, row=approval, decision="allow"):
                        return tool_error("PUBLISH_BLOCKED", "替代确认已失效，未发布草稿。")
                    await dao.set_plan_status(
                        db, previous.id, "superseded", session_id=session.db_id
                    )
                    plan.replaces_plan_id = previous.id
                plan.status = structured.AWAITING_CONFIRMATION
                published = True
                # The session and draft are locked. The first link and publication commit together.
                if not await dao.plan_record_exists(db, session_id=session.db_id, plan_id=plan.id):
                    record = await dao.add_record(
                        db, session_id=session.db_id, type="plan", summary=plan.title or "实施方案",
                        ref_id=plan.id, content=structured.plan_document(plan, rows),
                        extra={"plan_id": plan.id, "status": plan.status, "format_version": plan.format_version},
                    )
                    record_id = record.id
        if published:
            if replaces_plan_id is not None:
                notify_plan_changed(replaces_plan_id)
            notify_plan_changed(plan_id, record_id)
        state = current_plan()
        if state is not None:
            state.published_for_confirmation(plan_id)
        return f"方案 #{plan_id} 已发布。请用户查看后回复「确认实施 #{plan_id}」。"

    async def check_execution(db, plan, task, *, retry: bool) -> str | None:
        if task is None:
            return tool_error("TASK_REQUIRED", "当前操作需要已打开的工作任务。")
        if task.status not in dao.ACTIVE_TASK_STATUSES or task.plan_id != plan.id:
            return tool_error("TASK_MISMATCH", "本轮任务与方案不匹配或任务已结束。")
        keys = await list_plan_repository_ids(db, session_id=session.db_id, plan_id=plan.id)
        if not keys or set(keys) != {row.session_repo_id for row in task.repositories}:
            return tool_error("PLAN_REPOSITORY_MISMATCH", "任务与方案仓库范围不一致。")
        if retry and plan.status == "pending":
            return None
        if plan.format_version == 1:
            return None
        if plan.format_version != structured.STRUCTURED_FORMAT:
            return tool_error("INVALID_PLAN_VERSION", "不支持该方案格式版本。")
        rows = await structured.list_plan_steps(db, plan.id)
        if not rows or any(row.session_repo_id not in keys for row in rows):
            return tool_error("PLAN_REPOSITORY_MISMATCH", "方案步骤缺少有效的仓库绑定。")
        try:
            structured.validate_dependencies({row.step_id: row.depends_on for row in rows})
            await _check_repository_order(db, plan, rows)
            stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan.id)
        except ValueError:
            return tool_error("INVALID_PLAN_DEPENDENCIES", "步骤依赖或仓库交付顺序无效。")
        if plan.status == "executing":
            return None
        index = await structured.step_index(db, plan.id)
        for step in index:
            if step["status"] == "running":
                return tool_error("STEP_RUNNING", "方案仍有运行中的步骤。")
            if step["status"] == "failed":
                if step["requires_replan"] or not retry:
                    return tool_error("STEP_BLOCKED", "方案存在未处理的失败步骤或步骤要求重新规划。")
                if (step["attempt_count"] or 0) >= settings.plan_step_max_failures:
                    return tool_error("RETRY_LIMIT", "本轮步骤失败次数已达到上限。")
        stage = next_repository_stage(stages)
        if stage and not stage.verified:
            decision = _schedule(plan, index, settings, stage.binding.id)
            if not decision.ready and not decision.retryable:
                return tool_error("STEP_BLOCKED", "当前仓库没有满足依赖和重试条件的步骤。")
        if retry:
            now = datetime.now(UTC).isoformat()
            for row in rows:
                if row.status == "failed":
                    structured.reset_failed_step(row, reset_at=now)
            plan.started_at = plan.finished_at = plan.parallel_validation = None
        return None

    @tool(args_schema=PlanStatusArgs)
    async def updatePlanStatus(
        plan_id: int, action: PlanAction,
        replaces_plan_id: int | None = None,
        runtime: ToolRuntime = None,  # type: ignore[assignment]
    ) -> str:
        """按方案当前状态执行明确的状态机动作。"""
        turn = current_turn()
        state = current_plan()
        bound = current_task()
        if turn and (getattr(turn.session, "db_id", None), getattr(turn.session, "user_id", None)) != (
            session.db_id, session.user_id,
        ):
            return tool_error("SESSION_MISMATCH", "当前用户或会话与方案不匹配。")
        if action == "publish":
            if not can_publish:
                return tool_error("PUBLISH_FORBIDDEN", "当前角色没有发布方案的权限。")
            return await publish_plan(plan_id, replaces_plan_id, getattr(runtime, "tool_call_id", None))
        if replaces_plan_id is not None:
            return tool_error("INVALID_ARGUMENTS", "replaces_plan_id 仅可用于发布动作。")
        if bound and (bound.session_id != session.db_id or bound.plan_id not in (None, plan_id)):
            return tool_error("PLAN_MISMATCH", "不能修改其他工作区的方案状态。")
        if bound and bound.plan_read_only:
            return tool_error("PLAN_READ_ONLY", "本轮仅验证或交付，不能更改方案执行状态。")
        if state and state.confirmed_plan_id not in (None, plan_id):
            return tool_error("PLAN_MISMATCH", "方案与本轮已确认方案不一致。")
        advancing = action in {"confirm", "retry", "start"}
        if advancing:
            if not turn or not state or session.user_id is None:
                return tool_error("TURN_REQUIRED", "当前操作需要可核验的用户和会话轮次。")
            if plan_id in state.published or state.awaiting_confirmation_id == plan_id:
                return tool_error("PLAN_CONFIRMATION_REQUIRED", "本轮提请确认的方案不能在同轮确认或启动。")
        transition = {
            "confirm": (structured.AWAITING_CONFIRMATION, "pending"),
            "retry": ("failed", "pending"),
            "start": ("pending", "executing"),
            "complete": ("executing", "done"),
            "fail": ("executing", "failed"),
        }
        expected, status = transition[action]
        if action == "complete":
            try:
                await refresh_task_pulls(database, session, plan_id=plan_id, settings=settings, turn=turn)
            except ValueError:
                return tool_error("PR_SYNC_FAILED", "无法核验方案关联 PR 的最新状态。")
        async with database.session() as db:
            owner = await db.scalar(select(AgentSession.id).where(
                AgentSession.id == session.db_id, AgentSession.user_id == session.user_id,
            ))
            # Lock in the same order as close_work_task so close and start cannot deadlock.
            task = None
            if turn and advancing and turn.task_id and not turn.task_closed:
                task = await dao.get_task_by_id(db, session=session, task_id=turn.task_id, lock=True)
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
            if owner is None or plan is None:
                return tool_error("PLAN_NOT_FOUND", "未找到本会话的方案。")
            if plan.status not in (expected, status):
                return tool_error("INVALID_PLAN_STATE", "当前方案状态不允许此操作。", status=plan.status)
            if action == "confirm" and task and task.plan_id != plan.id:
                return tool_error("TASK_MISMATCH", "当前打开的任务与方案不匹配。")
            if action == "confirm" and plan.format_version != structured.STRUCTURED_FORMAT:
                return tool_error("INVALID_PLAN_VERSION", "该方案格式不支持确认。")
            if advancing and state and plan.status != "executing":
                known = state.pending_versions.get(plan_id)
                if (known and known != _version(plan)) or (not known and plan.updated_at > state.turn_started_at):
                    return tool_error("PLAN_CHANGED", "方案版本已变化，本轮授权不适用。")
            if action in {"start", "retry"}:
                error = await check_execution(db, plan, task, retry=action == "retry")
                if error:
                    return error
            if plan.status == status:
                return f"方案 {plan_id} 已处于 {status} 状态。"
            if plan.format_version == structured.STRUCTURED_FORMAT:
                if action == "complete":
                    remaining = await db.scalar(select(PlanStep.step_id).where(
                        PlanStep.plan_id == plan_id, PlanStep.status != "done",
                    ).limit(1))
                    if remaining is not None:
                        return tool_error("STEP_INCOMPLETE", "还有步骤未验收，无法完成方案。", step_id=remaining)
                    try:
                        stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan_id)
                    except ValueError:
                        return tool_error("PLAN_REPOSITORY_MISMATCH", "方案仓库绑定无效。")
                    if len(stages) > 1 and any(not stage.delivered for stage in stages):
                        return tool_error("DELIVERY_INCOMPLETE", "还有仓库未登记与最新提交匹配的 PR。")
                if action == "fail":
                    running = await db.scalar(select(PlanStep.step_id).where(
                        PlanStep.plan_id == plan_id, PlanStep.status == "running",
                    ).limit(1))
                    if running is not None:
                        return tool_error("STEP_RUNNING", "仍有正在执行的步骤。", step_id=running)
                    index = await structured.step_index(db, plan_id)
                    binding = bound.session_repo_id if bound and bound.plan_id == plan_id else None
                    decision = _schedule(plan, index, settings, binding)
                    if decision.ready or decision.retryable:
                        return tool_error("STEP_AVAILABLE", "仍有可执行或可重试步骤，不能直接标记方案失败。")
            await dao.set_plan_status(db, plan_id, status, session_id=session.db_id)
            version = None
            # Retry also clears timestamps. Its autoflush can expire the server-generated updated_at.
            if status == "pending":
                await db.refresh(plan, ["updated_at"])
                version = _version(plan)
        notify_plan_changed(plan_id)
        if turn and turn.opened_task.get("plan_id") == plan_id:
            turn.opened_task["plan_status"] = status
        if state is not None:
            state.plan_id = plan_id
            if version is not None:
                state.pending_versions[plan_id] = version
            else:
                state.pending_versions.pop(plan_id, None)
        return f"方案 {plan_id} 状态已更新为 {status}。"

    @tool(args_schema=GetPlanDeliveryArgs)
    async def getPlanDelivery(plan_id: int) -> str:
        """查看本会话方案的合并顺序、各仓验收和 PR 状态，以及下一段目标。"""
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None:
                return tool_error("PLAN_NOT_FOUND", "未找到本会话的方案。")
            try:
                stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan_id)
            except ValueError as exc:
                return tool_error("DELIVERY_UNAVAILABLE", str(exc))
            next_stage = next_repository_stage(stages)
            turn = current_turn()
            repositories = []
            for stage in stages:
                item = stage.payload()
                result = turn.pull_sync.get(stage.binding.repository_id) if turn else None
                if result and result["reason"] and (not stage.pull or needs_pull_check(result, stage.pull.id)):
                    item["sync_warning"] = {"reason": result["reason"], "checked_at": result["checked_at"]}
                repositories.append(item)
            return _json({
                "plan_id": plan_id,
                "repositories": repositories,
                "next_session_repo_id": next_stage.binding.id if next_stage else None,
            })

    @tool(args_schema=AdjustStepArgs)
    async def update_step_definition(
        plan_id: int, step_id: str, expected_version: str, reason: str,
        depends_on: list[str] | None = None, write_scope: list[str] | None = None,
        read_scope: list[str] | None = None,
    ) -> str:
        """仅在已绑定的实施任务中调整未开始步骤的技术依赖或读写范围。必须说明原因。"""
        bound = current_task()
        if not bound or bound.plan_read_only or bound.plan_id != plan_id or bound.session_id != session.db_id:
            return tool_error("STEP_UPDATE_BLOCKED", "只能调整当前绑定的实施方案。")
        state = current_plan()
        if state and state.confirmed_plan_id not in (None, plan_id):
            return tool_error("STEP_UPDATE_BLOCKED", "方案编号与本轮授权不一致。")
        try:
            async with database.session() as db:
                if not await structured.lock_structured_plan(
                    db, session_id=session.db_id, plan_id=plan_id, statuses=("executing",), touch=False,
                ):
                    return tool_error("STEP_UPDATE_BLOCKED", "未找到本会话正在执行的分步方案。")
                plan = await db.get(Plan, plan_id)
                if expected_version != _version(plan):
                    return tool_error("STEP_UPDATE_BLOCKED", "版本已变化。")
                rows = await structured.list_plan_steps(db, plan_id)
                step = next((row for row in rows if row.step_id == step_id), None)
                if not step or step.session_repo_id != bound.session_repo_id or step.status != "pending":
                    return tool_error("STEP_UPDATE_BLOCKED", "只能调整当前仓库的 pending 步骤。")
                patch = {k: v for k, v in {
                    "depends_on": depends_on, "read_scope": read_scope, "write_scope": write_scope,
                }.items() if v is not None}
                before = {k: getattr(step, k) for k in patch}
                if not _apply_step_revisions(db, plan, rows, {step_id: patch}, set()):
                    return "步骤没有实际变化。"
                await _check_repository_order(db, plan, rows)
                plan.updated_at = datetime.now(UTC)
                evidence = step.evidence or {}
                change = {"reason": reason, "before": before, "after": patch, "at": _version(plan)}
                step.evidence = {**evidence, "revisions": [*evidence.get("revisions", []), change]}
                await _refresh_execution(db, plan, settings, bound.session_repo_id)
                result = {
                    "plan_id": plan_id, "step_id": step_id, "version": _version(plan), "plan_status": plan.status,
                }
        except ValueError as exc:
            return tool_error("STEP_UPDATE_BLOCKED", str(exc))
        notify_plan_changed(plan_id)
        return _json(result)

    @tool(args_schema=RecordPlanStepArgs)
    async def recordPlanStep(
        plan_id: int,
        step_id: str,
        status: Literal["running", "resume", "done", "failed"],
        checks: list[CriterionEvidence] | None = None,
        artifacts: list[str] | None = None,
        failure_reason: str | None = None, execution_token: str | None = None,
        requires_replan: bool = False,
        commit_sha: str | None = None,
    ) -> str:
        """用 running 领取待执行步骤。续跑已有 running 步骤时用 resume 恢复原令牌。done/failed 回传令牌，done 需要逐项证据。"""
        bound = current_task()
        if requires_replan and status != "failed":
            return tool_error("INVALID_ARGUMENTS", "只有 failed 可以声明需要修订方案。")
        if bound and bound.plan_read_only:
            return tool_error("PLAN_READ_ONLY", "本轮仅交付现有改动，不修改方案步骤状态。")
        overlap = 0
        async with database.session() as db:
            if not await structured.lock_structured_plan(
                db, session_id=session.db_id, plan_id=plan_id, statuses=("executing", "done", "failed"), touch=False
            ):
                return tool_error("STEP_CLAIM_BLOCKED", "未找到本会话正在执行的分步方案。")
            plan = await db.get(Plan, plan_id)
            state = current_plan()
            if (
                state is not None
                and state.confirmed_plan_id is not None
                and state.confirmed_plan_id != plan_id
            ):
                return tool_error("STEP_CLAIM_BLOCKED", "只能回报主 Agent 本轮指定方案的步骤。")
            step = await db.get(PlanStep, (plan_id, step_id))
            if step is None:
                return tool_error("STEP_CLAIM_BLOCKED", "未找到指定步骤。")
            if bound and (bound.session_id != session.db_id or bound.plan_id not in (None, plan_id)):
                return tool_error("STEP_CLAIM_BLOCKED", "步骤目标与本轮方案工作区不匹配。")
            target_id = step.session_repo_id
            if target_id is None and bound is not None and bound.plan_id is not None:
                targets = await list_plan_repository_ids(db, session_id=session.db_id, plan_id=plan_id)
                if len(targets) != 1:
                    return tool_error("STEP_CLAIM_BLOCKED", f"步骤 {step_id} 缺少明确的方案仓库绑定。")
                target_id = targets[0]
            if target_id is not None and (bound is None or (bound.plan_id, bound.session_repo_id) != (plan_id, target_id)):
                return tool_error("STEP_CLAIM_BLOCKED", "步骤目标与本轮方案工作区不匹配。")
            evidence = dict(step.evidence or {})
            attempts = evidence.get("attempts")
            # Never mutate the nested list attached to the ORM's original JSONB value.
            attempts = list(attempts) if isinstance(attempts, list) else []
            if status in {"done", "failed"} and step.status == status and attempts:
                last = attempts[-1]
                receipt = {
                    "execution_token": execution_token, "status": status,
                    "checks": [check.model_dump() for check in checks or []],
                    "artifacts": artifacts or [], "commit_sha": commit_sha,
                    "failure_reason": failure_reason if status == "failed" else None,
                    "requires_replan": requires_replan,
                    "task_id": bound.task_id if bound else None,
                }
                if (execution_token and isinstance(last, dict)
                        and all(last.get(key) == value for key, value in receipt.items())):
                    return _json({"plan_id": plan_id, "step_id": step_id, "status": status,
                                  "plan_status": plan.status, "idempotent": True})
                return tool_error("STEP_CLAIM_BLOCKED", "结果或执行令牌与已完成尝试不一致，不能覆盖步骤回执。")
            if plan.status != "executing":
                return tool_error("STEP_CLAIM_BLOCKED", "方案当前未执行，不能领取或修改步骤。")
            attempt_count = len(attempts)
            claim = _claim_identity(step)
            run_id = current_logical_run.get()
            failure_scope = structured.failure_scope()
            failures = evidence.get("failures", 0) if evidence.get("failure_run") == failure_scope else 0
            owner = claim.get("task_id")
            if step.status == "running" and owner is not None and (bound is None or owner != bound.task_id):
                return tool_error("STEP_CLAIM_BLOCKED", "该步骤由其他执行任务领取。")
            if status == "resume" and step.status != "running":
                return tool_error("STEP_CLAIM_BLOCKED", "只有已领取并处于 running 的步骤可以恢复。")
            if step.status == "running" and status in ("running", "resume"):
                if execution_token is not None and execution_token != step.execution_token:
                    return tool_error("STEP_CLAIM_BLOCKED", "执行令牌已失效，不能恢复该步骤。")
                if step.execution_token is None and status == "running" and bound is None:
                    # Keep legacy, unbound pre-token steps compatible with the original claim flow.
                    step.execution_token = uuid4().hex
                    plan.updated_at = datetime.now(UTC)
                    return _json({"plan_id": plan_id, "step_id": step_id, "status": "running",
                                  "execution_token": step.execution_token})
                recover = (
                    status == "resume" or execution_token is not None
                    or (bound is not None and bound.operation == "resume" and run_id is not None
                        and claim.get("run_id") != run_id)
                )
                if not recover:
                    return tool_error("STEP_CLAIM_BLOCKED", "步骤已被领取。")
                if bound is None or bound.task_id is None or bound.plan_id != plan_id:
                    return tool_error("STEP_CLAIM_BLOCKED", "只有该步骤绑定的执行任务可以恢复令牌。")
                if step.execution_token is None:
                    step.execution_token = uuid4().hex
                claim = {"task_id": bound.task_id, "run_id": run_id}
                if evidence.get("claim") != claim:
                    step.evidence = {**evidence, "claim": claim}
                    plan.updated_at = datetime.now(UTC)
                if state is not None:
                    state.record_attempt(plan_id, step_id, attempt_count)
                return _json({
                    "plan_id": plan_id, "step_id": step_id, "status": "running",
                    "execution_token": step.execution_token, "resumed": True,
                    "attempts_used": failures,
                })
            if status == "running":
                if execution_token is not None:
                    return tool_error("STEP_CLAIM_BLOCKED", "领取步骤不能携带旧执行令牌。")
                if step.status not in ("pending", "failed"):
                    return tool_error("STEP_CLAIM_BLOCKED", "只有待执行或待重试步骤可以开始。")
                decision = _schedule(plan, await structured.step_index(db, plan_id), settings, target_id)
                eligibility = decision.states[step_id]
                logger.info("plan=%s step=%s claim=%s limit=%s", plan_id, step_id, eligibility, decision.limit)
                if eligibility == "failed":
                    return tool_error(
                        "STEP_BLOCKED", "步骤不满足本轮重试条件。", plan_id=plan_id, step_id=step_id,
                        attempts_used=failures, requires_replan=bool((step.evidence or {}).get("requires_replan")),
                    )
                if eligibility not in ("ready", "retryable"):
                    reason = {
                        "waiting_resource": "读写范围与正在执行的步骤冲突。",
                        "waiting_capacity": "已达到方案并发上限。",
                        "blocked": "前置步骤尚未验收，存在失败依赖。",
                    }.get(eligibility, "前置步骤尚未验收。")
                    return tool_error("STEP_BLOCKED", reason, step_id=step_id)
                attempt_number = attempt_count + 1
                step.execution_token = uuid4().hex
                overlap = await count_overlapping_plans(
                    db, plan_id=plan_id, session_id=session.db_id, paths=step.write_scope,
                    session_repo_id=target_id,
                )
                attempts.append({"attempt": attempt_number, "status": "running"})
                if bound is not None and bound.task_id is not None:
                    evidence["claim"] = {"task_id": bound.task_id, "run_id": run_id}
                step.evidence = {**evidence, "attempts": attempts}
            else:
                if step.status != "running":
                    return tool_error("STEP_CLAIM_BLOCKED", "只能结束正在执行的步骤。")
                if not execution_token or execution_token != step.execution_token:
                    return tool_error("STEP_CLAIM_BLOCKED", "执行令牌缺失或已失效，不能回写该步骤。")
                checks = checks or []
                if status == "done":
                    expected = set(range(1, len(step.done_criteria) + 1))
                    if (
                        not expected or len(checks) != len(expected)
                        or {check.criterion for check in checks} != expected
                        or any(not check.observation.strip() for check in checks)
                    ):
                        return tool_error("INVALID_ARGUMENTS", "每项验收标准须恰好有一条通过证据。")
                elif not (failure_reason or "").strip():
                    return tool_error("INVALID_ARGUMENTS", "失败步骤需要提供失败原因。")
                checks_data = [check.model_dump() for check in checks]
                artifacts_data = artifacts or []
                attempt_number = attempt_count or 1
                attempt_result = {
                    "attempt": attempt_number,
                    "status": status,
                    "checks": checks_data,
                    "artifacts": artifacts_data,
                    "execution_token": execution_token,
                    "task_id": bound.task_id if bound else None,
                    "commit_sha": commit_sha,
                    "requires_replan": requires_replan,
                    **({"failure_reason": failure_reason} if status == "failed" else {}),
                }
                if attempts and isinstance(attempts[-1], dict) and attempts[-1].get("status") == "running":
                    attempts[-1] = attempt_result
                else:
                    attempts.append(attempt_result)
                evidence.pop("claim", None)
                evidence.pop("commit_sha", None)
                step.evidence = {
                    **evidence,
                    "checks": checks_data,
                    "artifacts": artifacts_data,
                    "attempts": attempts,
                    **({"commit_sha": commit_sha} if commit_sha else {}),
                }
                if requires_replan:
                    step.evidence["requires_replan"] = True
                if status == "failed":
                    failures += 1
                    step.evidence.update(failure_reason=failure_reason, failure_run=failure_scope, failures=failures)
                else:
                    step.evidence.pop("failure_reason", None)
                step.execution_token = None
            step.status = status
            plan.updated_at = datetime.now(UTC)
            if status != "running":
                await _refresh_execution(db, plan, settings, target_id)
                logger.info("plan=%s step=%s result=%s plan_status=%s", plan_id, step_id, status, plan.status)
            plan_status = plan.status
        notify_plan_changed(plan_id)
        if status == "running" and state is not None:
            state.record_attempt(plan_id, step_id, attempt_number)
        result = {"plan_id": plan_id, "step_id": step_id, "status": status, "plan_status": plan_status}
        if status == "running":
            result["execution_token"] = step.execution_token
        if overlap:
            result["conflict_warning"] = (
                f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核写入范围和执行顺序。"
            )
        if status == "failed":
            used = failures
            result.update({
                "attempts_used": used,
                "failures_this_turn": used,
                "max_retries": (settings.plan_step_max_failures - 1),
                "retries_remaining": 0 if requires_replan else max(0, (settings.plan_step_max_failures - 1) - used + 1),
                "retry_available": not requires_replan and used <= (settings.plan_step_max_failures - 1),
                "requires_replan": requires_replan,
            })
        return _json(result)

    tools = [
        build_list_plan_repositories_tool(session), create_plan, updatePlanStatus, getPlanDelivery, recordPlanStep,
        *([update_step_definition] if can_adjust else []),
    ]
    for item in tools:
        item.handle_validation_error = invalid_arguments
    return tools
