"""Planner draft tools and the coder's small, version-pinned execution interface."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated, Literal

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.models import AgentSession, Plan, PlanStep
from ai_coding_harness.tools.context import get_configurable

if TYPE_CHECKING:
    from ai_coding_harness.tools.plan import PlanContext

DRAFT_TOOLS = ("createPlanDraft", "getPlanDraft", "savePlanSteps", "publishPlan")
PLANNER_TOOLS = (
    *DRAFT_TOOLS, "getPlan", "updatePlan", "updatePlanSteps", "deletePlan", "reportPlanning",
)


class StepOutline(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    step_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
    goal: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    write_scope: list[str] = Field(default_factory=list)


class StepDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str
    content_md: str = Field(min_length=1)
    done_criteria: list[str] = Field(min_length=1)


class CriterionEvidence(BaseModel):
    criterion: int = Field(ge=1, description="验收标准编号，从 1 开始")
    observation: str = Field(min_length=1, description="实际检查与通过的证据")


class PlanningFinding(BaseModel):
    finding: str = Field(min_length=1, max_length=180)
    source_paths: list[Annotated[str, Field(max_length=160)]] = Field(
        default_factory=list, max_length=3,
    )
    verified_commit: str = Field(default="", max_length=64)


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def format_manifest(db, plan: Plan) -> str:
    index = await structured.step_index(db, plan.id)
    done = {step["step_id"] for step in index if step["status"] == "done"}
    return _json({
        "plan_id": plan.id,
        "status": plan.status,
        "title": plan.title,
        "global_constraints": plan.content,
        "steps": index,
        "ready": [
            step["step_id"] for step in index
            if step["status"] == "pending" and done.issuperset(step["depends_on"])
        ],
    })


def build_structured_plan_tools(
    database: Database, ctx: PlanContext
) -> list[BaseTool]:
    @tool
    async def createPlanDraft(title: str, content: str, steps: list[StepOutline]) -> str:
        """建立方案草稿。content 写目标、范围、共享约束和整体验收；steps 写节点和直接依赖。"""
        if not title.strip() or not content.strip():
            return "方案需要标题和全局说明。"
        graph = {step.step_id: step.depends_on for step in steps}
        if len(graph) != len(steps):
            return "步骤 ID 重复。"
        try:
            structured.validate_dependencies(graph)
        except ValueError as exc:
            return str(exc)
        async with database.session() as db:
            plan = Plan(
                session_id=ctx.session_db_id, owner=ctx.owner, repo=ctx.repo, title=title.strip(),
                content=content, format_version=structured.STRUCTURED_FORMAT,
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
            return f"草稿 plan_id={plan.id}，待补正文：{', '.join(graph)}。"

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
                "title": plan.title,
                "content": plan.content,
                "steps": await structured.step_index(db, plan.id),
                "missing": await structured.missing_step_bodies(db, plan.id),
            })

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
                return "未找到本会话可编辑的草稿；已发布的方案需另出版本。"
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
    async def publishPlan(plan_id: int) -> str:
        """校验并发布完整草稿供用户确认，发布后冻结本版正文和依赖。"""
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
                latest = await dao.get_latest_plan(db, session_id=ctx.session_db_id)
                if latest is not None and (latest.status == "executing" or latest.id > plan_id):
                    return "会话有正在执行或更新的方案。请核对当前方案后再发布。"
                previous = await dao.get_replaceable_plan(db, session_id=ctx.session_db_id)
                if previous is not None and previous.id > plan_id:
                    return "会话已有更新的方案，请以该方案为准，或重新建立草稿。"
                if previous is not None:
                    await dao.set_plan_status(
                        db, previous.id, "superseded", session_id=ctx.session_db_id
                    )
                plan.status = structured.AWAITING_CONFIRMATION
        state = get_configurable("turn_state")
        if isinstance(state, TurnState):
            state.plan_id = plan_id
            state.planning_plan_id = plan_id
            state.awaiting_plan_confirmation_id = plan_id
        return f"方案 #{plan_id} 已发布。请用户查看后回复「确认实施 #{plan_id}」。"

    @tool
    async def reportPlanning(
        summary: Annotated[str, Field(min_length=1, max_length=400)],
        questions: Annotated[list[Annotated[str, Field(max_length=160)]], Field(max_length=3)] | None = None,
        findings: Annotated[list[PlanningFinding], Field(max_length=3)] | None = None,
    ) -> str:
        """向主控提交简短摘要、待确认事项及查实的仓库事实。方案正文与步骤留在方案库。"""
        state = get_configurable("turn_state")
        if not isinstance(state, TurnState):
            return "没有当前规划任务。"
        state.planning_report = {
            "summary": summary.strip(),
            "questions": questions or [],
            "findings": [
                item.model_dump(exclude_defaults=True) for item in (findings or [])
                if item.source_paths or item.verified_commit
            ],
        }
        return "摘要已提交。"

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
            return _json({
                "plan_id": plan_id, "step_id": step_id, "goal": step.goal,
                "status": step.status, "write_scope": step.write_scope,
                "content_md": step.content_md, "done_criteria": step.done_criteria,
                "upstream": upstream,
            })

    @tool
    async def recordPlanStep(
        plan_id: int,
        step_id: str,
        status: Literal["running", "done", "failed"],
        checks: list[CriterionEvidence] | None = None,
        artifacts: list[str] | None = None,
        failure_reason: str | None = None,
    ) -> str:
        """回写当前步骤。done 需要每项验收证据，artifacts 保存下游所需的产物引用。"""
        async with database.session() as db:
            if not await structured.lock_structured_plan(
                db, session_id=ctx.session_db_id, plan_id=plan_id, statuses=("executing",)
            ):
                return "未找到本会话正在执行的分步方案。"
            step = await db.get(PlanStep, (plan_id, step_id))
            if step is None:
                return "未找到指定步骤。"
            if status == step.status:
                return _json({"plan_id": plan_id, "step_id": step_id, "status": status})
            if status == "running":
                if step.status != "pending":
                    return "只有待执行步骤可以开始。"
                upstream = await structured.upstream_results(db, plan_id, step.depends_on)
                if missing := sorted(set(step.depends_on) - upstream.keys()):
                    return f"前置步骤尚未验收：{', '.join(missing)}。"
                running = await db.scalar(
                    select(PlanStep.step_id)
                    .where(PlanStep.plan_id == plan_id, PlanStep.status == "running")
                    .limit(1)
                )
                if running is not None:
                    return f"请先结束正在执行的步骤 {running}。"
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
                step.evidence = {
                    "checks": [check.model_dump() for check in checks],
                    "artifacts": artifacts or [],
                    **({"failure_reason": failure_reason} if status == "failed" else {}),
                }
            step.status = status
        return _json({"plan_id": plan_id, "step_id": step_id, "status": status})

    return [
        createPlanDraft, getPlanDraft, savePlanSteps, publishPlan, reportPlanning,
        readPlanStep, recordPlanStep,
    ]
