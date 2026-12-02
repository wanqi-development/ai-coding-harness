"""Planner draft tools and the coder's small, version-pinned execution interface."""

from __future__ import annotations

import json
from datetime import UTC, datetime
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
    *DRAFT_TOOLS, "getPlan", "updatePlan", "updatePlanSteps", "deletePlan",
    "updatePlanStatus", "reportPlanning",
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


async def format_manifest(db, plan: Plan, *, max_step_retries: int = 3) -> str:
    index = await structured.step_index(db, plan.id)
    done = {step["step_id"] for step in index if step["status"] == "done"}
    return _json({
        "plan_id": plan.id,
        "status": plan.status,
        "title": plan.title,
        "global_constraints": plan.content,
        "parallel_execution": plan.parallel_execution,
        "max_step_retries": max_step_retries,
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
    async def createPlanDraft(
        title: str, content: str, steps: list[StepOutline], parallel_execution: bool = False,
    ) -> str:
        """建立方案草稿。content 写目标、范围、共享约束和整体验收；steps 写节点和直接依赖。"""
        if not title.strip() or not content.strip():
            return "方案需要标题和全局说明。"
        if parallel_execution and any(step.write_scope and not structured.scope_paths(step.write_scope)
                                      for step in steps):
            return "并行方案的写入范围必须是仓库相对文件或目录路径，不能包含通配符。"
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
    async def publishPlan(plan_id: int, replaces_plan_id: int | None = None) -> str:
        """校验并发布完整草稿供用户确认。替代执行中方案时须明确给出方案 ID。"""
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
                if latest is not None and latest.id > plan_id:
                    return "会话已有更新的方案，请以该方案为准，或重新建立草稿。"

                if replaces_plan_id is not None:
                    if (
                        replaces_plan_id == plan_id
                        or latest is None
                        or latest.id != replaces_plan_id
                    ):
                        return "指定的替代方案不是本会话当前方案。"
                    previous = await dao.get_plan(
                        db, session_id=ctx.session_db_id, plan_id=replaces_plan_id
                    )
                    replaceable_statuses = (
                        "pending", "failed", "executing", structured.AWAITING_CONFIRMATION,
                    )
                    if (
                        previous is None
                        or previous.format_version != structured.STRUCTURED_FORMAT
                        or previous.status not in replaceable_statuses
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
                else:
                    if latest is not None and latest.status == "executing":
                        return "会话有正在执行的方案。请等待当前批次结束，或明确指定要替代的方案。"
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
                "upstream": upstream, "evidence": step.evidence or {},
            })

    @tool
    async def resetPlanStatus(plan_id: int) -> str:
        """重置失败的结构化方案。只把失败步骤恢复为 pending，保留已完成步骤与失败证据。"""
        async with database.session() as db:
            if not await structured.lock_structured_plan(
                db, session_id=ctx.session_db_id, plan_id=plan_id, statuses=("failed",)
            ):
                return "只能重置本会话中状态为 failed 的结构化方案。"
            plan = await db.get(Plan, plan_id)
            if plan is None or plan.format_version != structured.STRUCTURED_FORMAT:
                return "只能重置结构化方案。"
            steps = await structured.list_plan_steps(db, plan_id)
            running = [step.step_id for step in steps if step.status == "running"]
            if running:
                return f"方案仍有 running 步骤，不能重置：{', '.join(running)}。"

            reset_at = datetime.now(UTC).isoformat()
            reset_steps = []
            completed_steps = []
            for step in steps:
                if step.status == "done":
                    completed_steps.append(step.step_id)
                    continue
                if step.status != "failed":
                    continue
                evidence = dict(step.evidence or {})
                history = [
                    item for item in (evidence.get("reset_history") or [])
                    if isinstance(item, dict)
                ]
                previous_evidence = {
                    key: value for key, value in evidence.items() if key != "reset_history"
                }
                history.append({"reset_at": reset_at, "evidence": previous_evidence})
                step.status = "pending"
                step.evidence = {"reset_history": history}
                reset_steps.append(step.step_id)

            plan.status = "pending"
            plan.started_at = None
            plan.finished_at = None
            plan.parallel_validation = None

        return _json({
            "plan_id": plan_id,
            "status": "pending",
            "reset_steps": reset_steps,
            "preserved_done_steps": completed_steps,
            "next_action": "retry_failed_steps" if reset_steps else "rerun_final_validation",
            "requires_confirmation": True,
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
        """回写当前步骤。并行方案允许多个独立步骤同时 running。done 需要逐项证据；failed 返回重试额度。"""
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
        createPlanDraft, getPlanDraft, savePlanSteps, publishPlan, reportPlanning,
        readPlanStep, recordPlanStep, resetPlanStatus,
    ]
