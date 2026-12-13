"""Planner draft tools and the coder's small, version-pinned execution interface."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Literal

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.dao.plan_conflicts import count_overlapping_plans, count_plan_overlaps
from ai_coding_harness.db.dao.session_repositories import list_bindings
from ai_coding_harness.db.models import AgentSession, Plan, PlanStep
from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage, repository_order
from ai_coding_harness.tools.context import get_configurable

if TYPE_CHECKING:
    from ai_coding_harness.tools.plan import PlanContext

DRAFT_TOOLS = ("listPlanRepositories", "createPlanDraft", "getPlanDraft", "revisePlan", "savePlanSteps", "publishPlan")
PLANNER_TOOLS = (
    *DRAFT_TOOLS, "getPlan", "deletePlan",
    "updatePlanStatus", "resetPlanStatus",
)
_RESUMABLE_PLAN_STATUSES = ("pending", "failed", "executing")
_REPLACEABLE_PLAN_STATUSES = (*_RESUMABLE_PLAN_STATUSES, structured.AWAITING_CONFIRMATION)


class StepOutline(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    step_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    goal: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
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
    write_scope: list[str] | None = Field(default=None, description="完整的新写入范围，空列表清空范围。")
    session_repo_id: int | None = Field(
        default=None, gt=0, description="新目标仓库的会话绑定 ID；省略则保留。",
    )
    content_md: Annotated[str, StringConstraints(strip_whitespace=False)] | None = Field(
        default=None, min_length=1, description="新 Markdown 正文，省略则保留。",
    )
    done_criteria: list[str] | None = Field(default=None, min_length=1, description="完整的新验收标准，省略则保留。")


class CreatePlanDraftArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, description="方案名称。")
    content: str = Field(min_length=1, description="全局目标、约束和整体验收。")
    steps: list[StepOutline] = Field(min_length=1, description="按仓库划分的步骤及依赖。")
    parallel_execution: bool = Field(default=False, description="是否允许独立步骤并行。")


class GetPlanDeliveryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="要查询交付状态的方案编号。")


class RevisePlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="要原地修订的方案编号。")
    title: str | None = Field(default=None, description="新标题，仅适用于草稿。")
    content: str | None = Field(default=None, description="完整的新全局说明，仅适用于草稿。")
    steps: list[StepRevision] | None = Field(default=None, description="步骤补丁。已确认方案仅允许修改现有失败或未执行的步骤。")
    remove_step_ids: list[str] | None = Field(default=None, description="要删除的步骤 ID，仅适用于草稿。")


class StepDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str
    content_md: str = Field(min_length=1)
    done_criteria: list[str] = Field(min_length=1)


class CriterionEvidence(BaseModel):
    criterion: int = Field(ge=1, description="验收标准编号，从 1 开始")
    observation: str = Field(min_length=1, description="实际检查与通过的证据")


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _validate_outline(steps: list[StepOutline], *, parallel_execution: bool) -> None:
    if any(
        step.write_scope and not structured.scope_paths(step.write_scope)
        for step in steps if parallel_execution or step.session_repo_id is not None
    ):
        raise ValueError("写入范围必须是仓库相对文件或目录路径，不能包含通配符。")
    graph = {step.step_id: step.depends_on for step in steps}
    if len(graph) != len(steps):
        raise ValueError("步骤 ID 重复。")
    structured.validate_dependencies(graph)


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
    primary_id: int | None = None,
) -> tuple[list[str], list[str]]:
    existing = {row.step_id: row for row in rows}
    if missing := removed - existing.keys():
        raise ValueError(f"方案不存在这些步骤：{', '.join(sorted(missing))}。")
    if plan.status != "draft":
        if running := [row.step_id for row in rows if row.status == "running"]:
            raise ValueError(f"方案仍有 running 步骤，请等待当前批次结束：{', '.join(running)}。")
        if unknown := patches.keys() - existing.keys():
            raise ValueError(f"已确认方案只能修改现有步骤：{', '.join(sorted(unknown))}。")
        if protected := [key for key in patches if existing[key].status not in ("pending", "failed")]:
            raise ValueError(f"只能修订 pending 或 failed 步骤：{', '.join(protected)}。")

    outline = {
        row.step_id: StepOutline(
            step_id=row.step_id, goal=row.goal, depends_on=row.depends_on, write_scope=row.write_scope,
            session_repo_id=row.session_repo_id,
        )
        for row in rows if row.step_id not in removed
    }
    for step_id, fields in patches.items():
        structural = {name: value for name, value in fields.items() if name in StepOutline.model_fields}
        if step_id in outline:
            outline[step_id] = outline[step_id].model_copy(update=structural)
        else:
            if "goal" not in structural:
                raise ValueError(f"新增步骤 {step_id} 需要填写目标 goal。")
            outline[step_id] = StepOutline(step_id=step_id, **structural)
    _validate_outline(list(outline.values()), parallel_execution=plan.parallel_execution)
    if primary_id is not None or any(step.session_repo_id is not None for step in outline.values()):
        repository_order(outline.values(), primary_id)

    position = rows[-1].position if rows else 0
    updated = []
    reset = []
    now = datetime.now(UTC)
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
            if row.status == "failed":
                structured.reset_failed_step(row, reset_at=now.isoformat())
                reset.append(step_id)
        updated.append(step_id)
    return updated, reset


async def format_manifest(db, plan: Plan, *, max_step_retries: int = 3) -> str:
    index = await structured.step_index(db, plan.id)
    done = {step["step_id"] for step in index if step["status"] == "done"}
    state = get_configurable("turn_state")
    active_binding = (
        state.execution_session_repo_id
        if isinstance(state, TurnState) and state.execution_plan_id == plan.id else None
    )
    return _json({
        "plan_id": plan.id,
        "status": plan.status,
        "title": plan.title,
        "global_constraints": plan.content,
        "parallel_execution": plan.parallel_execution,
        "max_step_retries": max_step_retries,
        "steps": index,
        "active_session_repo_id": active_binding,
        "ready": [
            step["step_id"] for step in index
            if step["status"] == "pending" and done.issuperset(step["depends_on"])
            and (active_binding is None or step["session_repo_id"] in (None, active_binding))
        ],
    })


def build_structured_plan_tools(
    database: Database, ctx: PlanContext
) -> list[BaseTool]:
    def resolve_target(bindings, binding_id, step_id):
        if binding_id is not None:
            if not any(binding.id == binding_id for binding in bindings):
                raise ValueError(f"步骤 {step_id} 指定的仓库不属于本会话。")
            return binding_id
        if len(bindings) > 1:
            raise ValueError(f"多仓会话的步骤 {step_id} 必须指定 session_repo_id。")
        return bindings[0].id if bindings else None

    @tool
    async def listPlanRepositories() -> str:
        """列出本会话绑定的目标仓库、别名和 session_repo_id，不返回凭据。"""
        async with database.session() as db:
            bindings = await list_bindings(db, ctx.session_db_id)
            return _json({"repositories": [{
                "session_repo_id": binding.id, "alias": binding.alias,
                "url": binding.url, "is_primary": binding.is_primary,
            } for binding in bindings]})

    @tool(args_schema=CreatePlanDraftArgs)
    async def createPlanDraft(
        title: str, content: str, steps: list[StepOutline], parallel_execution: bool = False,
    ) -> str:
        """建立方案草稿。content 写目标、范围、共享约束和整体验收；steps 写节点和直接依赖。"""
        if not title.strip() or not content.strip():
            return "方案需要标题和全局说明。"
        try:
            _validate_outline(steps, parallel_execution=parallel_execution)
        except ValueError as exc:
            return str(exc)
        async with database.session() as db:
            bindings = await list_bindings(db, ctx.session_db_id)
            try:
                steps = [step.model_copy(update={
                    "session_repo_id": resolve_target(bindings, step.session_repo_id, step.step_id),
                }) for step in steps]
                _validate_outline(steps, parallel_execution=parallel_execution)
                if bindings:
                    repository_order(steps, next((b.id for b in bindings if b.is_primary), None))
            except ValueError as exc:
                return str(exc)
            plan = Plan(
                session_id=ctx.session_db_id, owner=ctx.owner, repo=ctx.repo, title=title.strip(),
                content=content, format_version=structured.STRUCTURED_FORMAT,
                parallel_execution=parallel_execution,
                status="draft",
            )
            db.add(plan)
            await db.flush()
            db.add_all([
                PlanStep(
                    plan_id=plan.id, position=position, done_criteria=[],
                    **step.model_dump(),
                )
                for position, step in enumerate(steps, 1)
            ])
            overlap = await count_plan_overlaps(
                db, plan_id=plan.id, session_id=ctx.session_db_id,
                targets=((step.session_repo_id, step.write_scope) for step in steps),
            )
            warning = (
                f"同仓库有 {overlap} 个其他活动方案可能重叠；发布前请核对范围或执行顺序。"
                if overlap else ""
            )
            return f"草稿 plan_id={plan.id}，待补正文：{', '.join(step.step_id for step in steps)}。{warning}"

    @tool
    async def getPlanDraft(plan_id: int | None = None) -> str:
        """查看本会话最新或指定草稿的全局说明、步骤索引和待补正文，以便继续分批保存。"""
        async with database.session() as db:
            query = select(Plan).where(
                Plan.session_id == ctx.session_db_id,
                Plan.status == "draft",
                Plan.format_version == structured.STRUCTURED_FORMAT,
            )
            if plan_id is not None:
                query = query.where(Plan.id == plan_id)
            plan = await db.scalar(query.order_by(Plan.id.desc()).limit(1))
            if plan is None:
                return "没有可继续编辑的方案草稿。"
            return _json({
                "plan_id": plan.id,
                **({"replaces_plan_id": plan.replaces_plan_id} if plan.replaces_plan_id else {}),
                "title": plan.title,
                "content": plan.content,
                "steps": await structured.step_index(db, plan.id),
                "missing": await structured.missing_step_bodies(db, plan.id),
            })

    @tool(args_schema=RevisePlanArgs)
    async def revisePlan(
        plan_id: int,
        title: str | None = None,
        content: str | None = None,
        steps: list[StepRevision] | None = None,
        remove_step_ids: list[str] | None = None,
    ) -> str:
        """原地修订本会话的分步方案，沿用原 plan_id。

        草稿可改标题、全局说明和步骤结构。已确认的当前方案只允许修改现有
        pending 或 failed 步骤，支持同时提交目标、依赖、写入范围、正文和验收标准；
        等当前批次结束后再修订。修订成功后状态为 executing，由主控读取清单并继续派发，
        无需再调用 publishPlan。被修订的失败步骤归档失败证据后恢复为 pending。
        """
        if (title is not None and not title.strip()) or (content is not None and not content.strip()):
            return "方案标题和全局说明不能留空。"
        steps = steps or []
        removed = remove_step_ids or []
        changed_ids = {step.step_id for step in steps}
        removed_ids = set(removed)
        if len(changed_ids) != len(steps) or len(removed_ids) != len(removed):
            return "步骤 ID 重复。"
        if changed_ids & removed_ids:
            return "同一步骤不能同时修改和移除。"

        state = get_configurable("turn_state")
        try:
            patches = {step.step_id: _revision_fields(step) for step in steps}
            async with database.session() as db:
                await db.scalar(
                    select(AgentSession.id)
                    .where(AgentSession.id == ctx.session_db_id)
                    .with_for_update()
                )
                if not await structured.lock_structured_plan(
                    db, session_id=ctx.session_db_id, plan_id=plan_id,
                    statuses=("draft", *_RESUMABLE_PLAN_STATUSES), touch=False,
                ):
                    return "未找到本会话可修订的草稿或已确认方案。"
                plan = await db.get(Plan, plan_id)
                assert plan is not None
                editing_draft = plan.status == "draft"
                if not editing_draft:
                    if (
                        isinstance(state, TurnState)
                        and state.confirmed_plan_id not in (None, plan_id)
                    ):
                        raise ValueError("修订方案编号与本轮已获授权的方案编号不一致。")
                    if title is not None or content is not None or removed:
                        raise ValueError("已确认方案只允许修改现有步骤，标题、全局说明和步骤数量不可变。")
                    if not patches:
                        raise ValueError("请提供要修订的失败或未执行步骤。")

                rows = await structured.list_plan_steps(db, plan_id)
                bindings = await list_bindings(db, ctx.session_db_id)
                existing_ids = {row.step_id for row in rows}
                for step_id, fields in patches.items():
                    if "session_repo_id" in fields or step_id not in existing_ids:
                        fields["session_repo_id"] = resolve_target(
                            bindings, fields.get("session_repo_id"), step_id,
                        )
                updated, reset = _apply_step_revisions(
                    db, plan, rows, patches, removed_ids,
                    next((b.id for b in bindings if b.is_primary), None),
                )
                if title is not None:
                    plan.title = title.strip()
                if content is not None:
                    plan.content = content
                if removed:
                    existing = {row.step_id: row for row in rows}
                    for step_id in removed:
                        await db.delete(existing[step_id])
                now = datetime.now(UTC)
                if not editing_draft:
                    if not updated:
                        raise ValueError("步骤没有实际变更，方案状态保持原样。")
                    plan.status = "executing"
                    plan.started_at = plan.started_at or now
                    plan.finished_at = None
                    plan.parallel_validation = None
                if updated or removed or title is not None or content is not None:
                    plan.updated_at = now
                result = {
                    "plan_id": plan_id,
                    "status": plan.status,
                    "updated_steps": updated,
                    "reset_steps": reset,
                }
                if editing_draft:
                    result.update({
                        "replaces_plan_id": plan.replaces_plan_id,
                        "updated_fields": [
                            name for name, value in (("title", title), ("content", content))
                            if value is not None
                        ],
                        "removed_steps": removed,
                        "missing": await structured.missing_step_bodies(db, plan_id),
                    })
                rows = await structured.list_plan_steps(db, plan_id)
                overlap = await count_plan_overlaps(
                    db, plan_id=plan_id, session_id=ctx.session_db_id,
                    targets=((row.session_repo_id, row.write_scope) for row in rows),
                )
                if overlap:
                    result["conflict_warning"] = (
                        f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核范围或执行顺序。"
                    )
        except ValueError as exc:
            return str(exc)

        if not editing_draft:
            if isinstance(state, TurnState):
                state.plan_id = state.confirmed_plan_id = plan_id
                if state.awaiting_plan_confirmation_id == plan_id:
                    state.awaiting_plan_confirmation_id = None
                for step_id in reset:
                    state.plan_step_attempts.pop((plan_id, step_id), None)
            result["next_action"] = "resume_execution"
        return _json(result)

    @tool
    async def savePlanSteps(plan_id: int, steps: list[StepDetails]) -> str:
        """按步骤或批次保存草稿内容。只写指定 step_id 的完整正文和验收标准。"""
        pending = {step.step_id: step for step in steps}
        if not steps or len(pending) != len(steps):
            return "需要一个或多个不同的步骤 ID。"
        if any(not step.content_md.strip() for step in steps):
            return "步骤正文不能留空。"
        if any(not criterion.strip() for step in steps for criterion in step.done_criteria):
            return "验收标准不能包含空项。"
        async with database.session() as db:
            if not await structured.lock_structured_plan(
                db, session_id=ctx.session_db_id, plan_id=plan_id, statuses=("draft",)
            ):
                return "未找到本会话可编辑的草稿；已确认方案用 revisePlan 原地修订步骤。"
            rows = await structured.list_plan_steps(db, plan_id, list(pending))
            missing = sorted(pending.keys() - {row.step_id for row in rows})
            if missing:
                return f"草稿不存在这些步骤：{', '.join(missing)}。"
            for row in rows:
                details = pending[row.step_id]
                row.content_md = details.content_md
                row.done_criteria = [criterion.strip() for criterion in details.done_criteria]
            incomplete = await structured.missing_step_bodies(db, plan_id)
            return f"已保存 {', '.join(pending)}。待补正文：{', '.join(incomplete) or '无'}。"

    @tool
    async def publishPlan(plan_id: int, replaces_plan_id: int | None = None) -> str:
        """发布独立草稿供用户确认。仅当用户明确要求放弃旧方案时才传 replaces_plan_id。"""
        async with database.session() as db:
            await db.scalar(
                select(AgentSession.id).where(AgentSession.id == ctx.session_db_id).with_for_update()
            )
            if not await structured.lock_structured_plan(
                db, session_id=ctx.session_db_id, plan_id=plan_id,
                statuses=("draft", structured.AWAITING_CONFIRMATION),
            ):
                return "未找到可发布的草稿。"
            plan = await db.get(Plan, plan_id)
            assert plan is not None
            if plan.status == "draft":
                rows = await structured.list_plan_steps(db, plan_id)
                missing = [
                    row.step_id for row in rows if not row.content_md or not row.done_criteria
                ]
                if missing:
                    return f"仍缺正文或验收标准：{', '.join(missing)}。"
                try:
                    structured.validate_dependencies({row.step_id: row.depends_on for row in rows})
                except ValueError as exc:
                    return str(exc)
                if replaces_plan_id is not None:
                    if replaces_plan_id == plan_id:
                        return "不能用方案替代它自己。"
                    previous = await dao.get_plan(
                        db, session_id=ctx.session_db_id, plan_id=replaces_plan_id
                    )
                    if (
                        previous is None
                        or previous.format_version != structured.STRUCTURED_FORMAT
                        or previous.status not in _REPLACEABLE_PLAN_STATUSES
                    ):
                        return "指定方案当前状态不支持替代。"
                    if not await structured.lock_structured_plan(
                        db, session_id=ctx.session_db_id, plan_id=replaces_plan_id,
                        statuses=(previous.status,),
                    ):
                        return "替代方案状态已变化，请重新核对后发布。"
                    running = await db.scalar(
                        select(PlanStep.step_id)
                        .where(
                            PlanStep.plan_id == replaces_plan_id,
                            PlanStep.status == "running",
                        )
                        .limit(1)
                    )
                    if running is not None:
                        return f"替代方案仍有运行中的步骤 {running}，请等待当前批次结束。"
                    await dao.set_plan_status(
                        db, previous.id, "superseded", session_id=ctx.session_db_id
                    )
                    plan.replaces_plan_id = previous.id
                plan.status = structured.AWAITING_CONFIRMATION
        state = get_configurable("turn_state")
        if isinstance(state, TurnState):
            state.plan_id = plan_id
            state.awaiting_plan_confirmation_id = plan_id
        return f"方案 #{plan_id} 已发布。请用户查看后回复「确认实施 #{plan_id}」。"

    @tool(args_schema=GetPlanDeliveryArgs)
    async def getPlanDelivery(plan_id: int) -> str:
        """查看本会话方案的合并顺序、各仓验收和 PR 状态，以及下一段目标。"""
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=ctx.session_db_id, plan_id=plan_id)
            if plan is None:
                return "未找到本会话的方案。"
            try:
                stages = await list_repository_stages(db, session_id=ctx.session_db_id, plan_id=plan_id)
            except ValueError as exc:
                return str(exc)
            next_stage = next_repository_stage(stages)
            return _json({
                "plan_id": plan_id,
                "repositories": [stage.payload() for stage in stages],
                "next_session_repo_id": next_stage.binding.id if next_stage else None,
            })

    @tool
    async def readPlanStep(plan_id: int, step_id: str) -> str:
        """读取已确认方案中的一个步骤原文、写入范围、验收标准和直接前置产物。"""
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=ctx.session_db_id, plan_id=plan_id)
            if (
                plan is None or plan.format_version != structured.STRUCTURED_FORMAT
                or plan.status not in ("pending", "executing", "done", "failed")
            ):
                return "未找到本会话已确认且可执行的分步方案。"
            step = await db.get(PlanStep, (plan_id, step_id))
            if step is None:
                return "未找到指定步骤。"
            upstream = await structured.upstream_results(db, plan_id, step.depends_on)
            if missing := sorted(set(step.depends_on) - upstream.keys()):
                return f"前置步骤尚未验收：{', '.join(missing)}。"
            overlap = await count_overlapping_plans(
                db, plan_id=plan_id, session_id=ctx.session_db_id, paths=step.write_scope,
                session_repo_id=step.session_repo_id,
            )
            return _json({
                "plan_id": plan_id, "step_id": step_id, "goal": step.goal,
                **({"conflict_warning": f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核写入范围。"}
                   if overlap else {}),
                "status": step.status, "write_scope": step.write_scope,
                "session_repo_id": step.session_repo_id,
                "content_md": step.content_md, "done_criteria": step.done_criteria,
                "upstream": upstream, "evidence": step.evidence or {},
            })

    @tool
    async def resetPlanStatus(plan_id: int) -> str:
        """按用户请求重置失败方案，保留已验收步骤和失败证据，重置后等待实施确认。"""
        try:
            async with database.session() as db:
                result = await structured.reset_failed_plan(
                    db, session_id=ctx.session_db_id, plan_id=plan_id, confirmed=False,
                )
        except ValueError as exc:
            return str(exc)
        return _json(result)

    @tool
    async def recordPlanStep(
        plan_id: int,
        step_id: str,
        status: Literal["running", "done", "failed"],
        checks: list[CriterionEvidence] | None = None,
        artifacts: list[str] | None = None,
        failure_reason: str | None = None,
    ) -> str:
        """回写当前步骤。并行方案允许多个独立步骤同时 running。done 需要逐项证据；failed 返回重试额度。"""
        current_state = get_configurable("turn_state")
        if isinstance(current_state, TurnState) and current_state.delivery_only:
            return "本轮仅交付现有改动，不修改方案步骤状态。"
        overlap = 0
        async with database.session() as db:
            if not await structured.lock_structured_plan(
                db, session_id=ctx.session_db_id, plan_id=plan_id, statuses=("executing",)
            ):
                return "未找到本会话正在执行的分步方案。"
            plan = await db.get(Plan, plan_id)
            state = get_configurable("turn_state")
            if (
                isinstance(state, TurnState)
                and state.confirmed_plan_id is not None
                and state.confirmed_plan_id != plan_id
            ):
                return "只能回报主 Agent 本轮指定方案的步骤。"
            step = await db.get(PlanStep, (plan_id, step_id))
            if step is None:
                return "未找到指定步骤。"
            if status == step.status:
                return _json({"plan_id": plan_id, "step_id": step_id, "status": status})
            evidence = dict(step.evidence or {})
            attempts = [
                item for item in (evidence.get("attempts") or [])
                if isinstance(item, dict)
            ]
            attempt_key = (plan_id, step_id)
            attempts_this_turn = (
                state.plan_step_attempts.get(attempt_key, 0)
                if isinstance(state, TurnState)
                else len(attempts)
            )
            if status == "running":
                if step.status not in ("pending", "failed"):
                    return "只有待执行或待重试步骤可以开始。"
                if attempts_this_turn >= ctx.max_step_retries + 1:
                    return _json({
                        "plan_id": plan_id,
                        "step_id": step_id,
                        "status": step.status,
                        "retry_available": False,
                        "attempts_used": attempts_this_turn,
                        "max_retries": ctx.max_step_retries,
                    })
                upstream = await structured.upstream_results(db, plan_id, step.depends_on)
                if missing := sorted(set(step.depends_on) - upstream.keys()):
                    return f"前置步骤尚未验收：{', '.join(missing)}。"
                if plan is None or not plan.parallel_execution:
                    running = await db.scalar(
                        select(PlanStep.step_id)
                        .where(
                            PlanStep.plan_id == plan_id,
                            PlanStep.status == "running",
                            PlanStep.step_id != step_id,
                        )
                        .limit(1)
                    )
                    if running is not None:
                        return f"请先结束正在执行的步骤 {running}。"
                attempt_number = attempts_this_turn + 1
                target_id = step.session_repo_id
                if target_id is None and isinstance(state, TurnState) and state.execution_plan_id is not None:
                    bindings = await list_bindings(db, ctx.session_db_id)
                    target_id = next((binding.id for binding in bindings if binding.is_primary), None)
                if target_id is not None:
                    if not isinstance(state, TurnState) or (
                        state.execution_plan_id, state.execution_session_repo_id
                    ) != (plan_id, target_id):
                        return "步骤目标与本轮方案工作区不匹配，请按方案编号重新进入执行。"
                overlap = await count_overlapping_plans(
                    db, plan_id=plan_id, session_id=ctx.session_db_id, paths=step.write_scope,
                    session_repo_id=step.session_repo_id,
                )
                if isinstance(state, TurnState):
                    state.plan_step_attempts[attempt_key] = attempt_number
                attempts.append({"attempt": attempt_number, "status": "running"})
                step.evidence = {**evidence, "attempts": attempts}
            else:
                if step.status != "running":
                    return "只能结束正在执行的步骤。"
                checks = checks or []
                if status == "done":
                    expected = set(range(1, len(step.done_criteria) + 1))
                    if (
                        len(checks) != len(expected)
                        or {check.criterion for check in checks} != expected
                        or any(not check.observation.strip() for check in checks)
                    ):
                        return "每项验收标准须恰好有一条通过证据。"
                elif not (failure_reason or "").strip():
                    return "失败步骤需要提供失败原因。"
                checks_data = [check.model_dump() for check in checks]
                artifacts_data = artifacts or []
                attempt_number = attempts_this_turn or (
                    int(attempts[-1].get("attempt", 1)) if attempts else 1
                )
                attempt_result = {
                    "attempt": attempt_number,
                    "status": status,
                    "checks": checks_data,
                    "artifacts": artifacts_data,
                    **({"failure_reason": failure_reason} if status == "failed" else {}),
                }
                if attempts and attempts[-1].get("status") == "running":
                    attempts[-1] = attempt_result
                else:
                    attempts.append(attempt_result)
                step.evidence = {
                    "checks": checks_data,
                    "artifacts": artifacts_data,
                    "attempts": attempts,
                    **({"reset_history": evidence["reset_history"]}
                       if isinstance(evidence.get("reset_history"), list) else {}),
                    **({"failure_reason": failure_reason} if status == "failed" else {}),
                }
            step.status = status
        result = {"plan_id": plan_id, "step_id": step_id, "status": status}
        if overlap:
            result["conflict_warning"] = (
                f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核写入范围和执行顺序。"
            )
        if status == "failed":
            used = attempt_number
            result.update({
                "attempts_used": used,
                "max_retries": ctx.max_step_retries,
                "retries_remaining": max(0, ctx.max_step_retries - used + 1),
                "retry_available": used <= ctx.max_step_retries,
            })
        return _json(result)

    return [
        listPlanRepositories, createPlanDraft, getPlanDraft, revisePlan, savePlanSteps, publishPlan,
        getPlanDelivery, readPlanStep, recordPlanStep, resetPlanStatus,
    ]
