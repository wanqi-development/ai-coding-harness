"""Planner draft tools and the coder's small, version-pinned execution interface."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.dao.plan_conflicts import count_overlapping_plans, count_plan_overlaps
from ai_coding_harness.db.dao.plan_repositories import list_plan_repository_ids, sync_plan_repositories
from ai_coding_harness.db.dao.session_repositories import list_bindings
from ai_coding_harness.db.models import AgentSession, Plan, PlanStep
from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.context import get_configurable

DRAFT_TOOLS = ("listPlanRepositories", "create_plan", "get_plan", "updatePlanStatus")
PLANNER_TOOLS = (*DRAFT_TOOLS, "deletePlan")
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


class CreatePlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int | None = Field(default=None, gt=0, description="原方案编号。省略创建新草稿，传入则保存草稿或修正失败方案。")
    title: str | None = Field(default=None, min_length=1, description="方案标题，创建时必填。")
    content: str | None = Field(default=None, min_length=1, description="方案全局正文，创建时必填。")
    steps: list[StepRevision] | None = Field(default=None, description="按步骤 ID 新增或更新目标、依赖、写入范围、正文和验收标准。")
    parallel_execution: bool | None = Field(default=None, description="是否允许独立步骤并行。省略时沿用原设置，新建默认关闭。")
    remove_step_ids: list[str] | None = Field(default=None, description="仅草稿可显式删除指定步骤。")


class PlanStatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="目标方案编号。")
    action: Literal["publish", "confirm", "start", "complete", "fail"] = Field(description="状态机动作：发布、确认、开始、完成或失败。")
    replaces_plan_id: int | None = Field(default=None, gt=0, description="仅发布时可传。用户明确要求替代旧方案时指定其编号。")


class GetPlanDeliveryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="要查询交付状态的方案编号。")


class CriterionEvidence(BaseModel):
    criterion: int = Field(ge=1, description="验收标准编号，从 1 开始")
    observation: str = Field(min_length=1, description="实际检查与通过的证据")


class RecordPlanStepArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0, description="本轮绑定的方案编号。")
    step_id: str = Field(min_length=1, description="要回写的方案步骤 ID。")
    status: Literal["running", "done", "failed"] = Field(description="开始或重试、验收通过，或执行失败。")
    checks: list[CriterionEvidence] | None = Field(default=None, description="验收证据。完成步骤时按验收标准逐项填写。")
    artifacts: list[str] | None = Field(default=None, description="可查证的产物引用，例如仓库路径或提交 SHA。")
    failure_reason: str | None = Field(default=None, description="失败步骤的具体原因，标记 failed 时必填。")


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _validate_write_scope(step: StepOutline) -> None:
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
        previous = outline.get(step_id)
        if previous is None:
            if "goal" not in structural:
                raise ValueError(f"新增步骤 {step_id} 需要填写目标 goal。")
            candidate = StepOutline(step_id=step_id, **structural)
        else:
            candidate = previous.model_copy(update=structural)
        if previous is None or candidate.write_scope != previous.write_scope:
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
        "missing": await structured.missing_step_details(db, plan.id),
        "ready": [
            step["step_id"] for step in index
            if step["status"] == "pending" and done.issuperset(step["depends_on"])
            and (active_binding is None or step["session_repo_id"] in (None, active_binding))
        ],
    })


def build_list_plan_repositories_tool(session: Session) -> BaseTool:
    @tool
    async def listPlanRepositories() -> str:
        """列出本会话绑定的目标仓库及其 session_repo_id，不返回凭据。"""
        return _json({"repositories": [{
            "session_repo_id": binding.id, "full_name": binding.full_name,
            "url": binding.url, "platform": binding.platform,
        } for binding in session.repositories.values()]})

    return listPlanRepositories


def build_structured_plan_tools(
    database: Database, session: Session, settings: Settings, *, can_publish: bool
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
        remove_step_ids: list[str] | None = None,
    ) -> str:
        """创建或保存草稿，或原地修正failed或pending方案。修正成功后恢复为待执行。"""
        if (title is not None and not title.strip()) or (content is not None and not content.strip()):
            return "方案标题和全局说明不能留空。"
        if plan_id is None and (title is None or content is None):
            return "创建草稿需要标题和全局说明。"
        steps = steps or []
        removed = set(remove_step_ids or [])
        ids = {step.step_id for step in steps}
        if len(ids) != len(steps) or len(removed) != len(remove_step_ids or []):
            return "步骤 ID 重复。"
        if ids & removed:
            return "同一步骤不能同时修改和移除。"

        state = get_configurable("turn_state")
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
                        statuses=("draft", "failed"), touch=False,
                    ):
                        return "仅可保存本会话草稿或修正本会话失败方案。"
                    plan = await db.get(Plan, plan_id)
                    rows = await structured.list_plan_steps(db, plan_id)

                repairing = plan.status == "failed"
                if repairing and isinstance(state, TurnState) and state.confirmed_plan_id not in (None, plan.id):
                    raise ValueError("修正方案编号与本轮已获授权的方案编号不一致。")
                if repairing and removed:
                    raise ValueError("失败方案只能修改已有的失败或待执行步骤。")

                plan_fields = {key: value for key, value in (
                    ("title", title), ("content", content), ("parallel_execution", parallel_execution),
                ) if value is not None and getattr(plan, key) != value}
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
                updated = _apply_step_revisions(db, plan, rows, patches, removed)
                for step_id in removed:
                    await db.delete(existing[step_id])
                reset = []
                if repairing:
                    if not updated and not plan_fields:
                        raise ValueError("方案没有实际变更，状态保持原样。")
                    now = datetime.now(UTC)
                    for row in rows:
                        if row.status == "failed":
                            structured.reset_failed_step(row, reset_at=now.isoformat())
                            reset.append(row.step_id)
                    plan.status = "pending"
                    plan.started_at = None
                    plan.finished_at = None
                    plan.parallel_validation = None
                await db.flush()
                current = await structured.list_plan_steps(db, plan.id)
                if graph_changed:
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
            return str(exc)

        if repairing and isinstance(state, TurnState):
            state.plan_id = result["plan_id"]
            if state.awaiting_plan_confirmation_id == state.plan_id:
                state.awaiting_plan_confirmation_id = None
            for step_id in reset:
                state.plan_step_attempts.pop((result["plan_id"], step_id), None)
        return _json(result)

    async def publish_plan(plan_id: int, replaces_plan_id: int | None = None) -> str:
        """发布独立草稿供用户确认。仅当用户明确要求放弃旧方案时才传 replaces_plan_id。"""
        async with database.session() as db:
            await db.scalar(
                select(AgentSession.id).where(AgentSession.id == session.db_id).with_for_update()
            )
            if not await structured.lock_structured_plan(
                db, session_id=session.db_id, plan_id=plan_id,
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
                    bindings = await list_bindings(db, session.db_id)
                    await sync_plan_repositories(db, plan=plan, steps=rows, binding_ids={b.id for b in bindings})
                except ValueError as exc:
                    return str(exc)
                if replaces_plan_id is not None:
                    if replaces_plan_id == plan_id:
                        return "不能用方案替代它自己。"
                    previous = await dao.get_plan(
                        db, session_id=session.db_id, plan_id=replaces_plan_id
                    )
                    if (
                        previous is None
                        or previous.format_version != structured.STRUCTURED_FORMAT
                        or previous.status not in _REPLACEABLE_PLAN_STATUSES
                    ):
                        return "指定方案当前状态不支持替代。"
                    if not await structured.lock_structured_plan(
                        db, session_id=session.db_id, plan_id=replaces_plan_id,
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
                        db, previous.id, "superseded", session_id=session.db_id
                    )
                    plan.replaces_plan_id = previous.id
                plan.status = structured.AWAITING_CONFIRMATION
        state = get_configurable("turn_state")
        if isinstance(state, TurnState):
            state.plan_id = plan_id
            state.awaiting_plan_confirmation_id = plan_id
        return f"方案 #{plan_id} 已发布。请用户查看后回复「确认实施 #{plan_id}」。"

    @tool(args_schema=PlanStatusArgs)
    async def updatePlanStatus(
        plan_id: int, action: Literal["publish", "confirm", "start", "complete", "fail"],
        replaces_plan_id: int | None = None,
    ) -> str:
        """按方案当前状态执行明确的状态机动作。"""
        if action == "publish":
            if not can_publish:
                return "请由独立 Plan 或 Planner 发布方案。"
            return await publish_plan(plan_id, replaces_plan_id)
        if replaces_plan_id is not None:
            return "replaces_plan_id 仅可用于发布动作。"
        state = get_configurable("turn_state")
        if action == "confirm":
            # User confirmation is resolved by the turn entry point, not inferred from a tool argument.
            if not isinstance(state, TurnState) or state.confirmed_plan_id != plan_id:
                return "请由用户确认实施该方案。"
        transition = {
            "confirm": (structured.AWAITING_CONFIRMATION, "pending"),
            "start": ("pending", "executing"),
            "complete": ("executing", "done"),
            "fail": ("executing", "failed"),
        }
        expected, status = transition[action]
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
            if plan is None:
                return "未找到本会话的方案。"
            if plan.status == status:
                return f"方案 {plan_id} 已处于 {status} 状态。"
            if plan.status != expected:
                return "当前方案状态不允许此操作，请先确认方案或核对执行状态。"
            if plan.format_version == structured.STRUCTURED_FORMAT:
                if action == "complete":
                    remaining = await db.scalar(select(PlanStep.step_id).where(
                        PlanStep.plan_id == plan_id, PlanStep.status != "done",
                    ).limit(1))
                    if remaining is not None:
                        return f"还有步骤未验收（{remaining}），无法完成方案。"
                    stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan_id)
                    if len(stages) > 1 and any(not stage.delivered for stage in stages):
                        return "还有仓库未登记与最新提交匹配的 PR，不能完成整个多仓方案。"
                if action == "fail":
                    running = await db.scalar(select(PlanStep.step_id).where(
                        PlanStep.plan_id == plan_id, PlanStep.status == "running",
                    ).limit(1))
                    if running is not None:
                        return f"请先记录正在执行的步骤 {running} 的结果和失败原因。"
            await dao.set_plan_status(db, plan_id, status, session_id=session.db_id)
        if isinstance(state, TurnState):
            state.plan_id = plan_id
        return f"方案 {plan_id} 状态已更新为 {status}。"

    @tool(args_schema=GetPlanDeliveryArgs)
    async def getPlanDelivery(plan_id: int) -> str:
        """查看本会话方案的合并顺序、各仓验收和 PR 状态，以及下一段目标。"""
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None:
                return "未找到本会话的方案。"
            try:
                stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan_id)
            except ValueError as exc:
                return str(exc)
            next_stage = next_repository_stage(stages)
            return _json({
                "plan_id": plan_id,
                "repositories": [stage.payload() for stage in stages],
                "next_session_repo_id": next_stage.binding.id if next_stage else None,
            })

    @tool(args_schema=RecordPlanStepArgs)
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
                db, session_id=session.db_id, plan_id=plan_id, statuses=("executing", "failed")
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
                if plan.status == "failed" and step.status != "failed":
                    return "方案已失败，当前只能重试失败步骤。"
                if attempts_this_turn >= settings.plan_step_max_retries + 1:
                    return _json({
                        "plan_id": plan_id,
                        "step_id": step_id,
                        "status": step.status,
                        "retry_available": False,
                        "attempts_used": attempts_this_turn,
                        "max_retries": settings.plan_step_max_retries,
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
                    targets = await list_plan_repository_ids(db, session_id=session.db_id, plan_id=plan_id)
                    if len(targets) != 1:
                        return f"步骤 {step_id} 缺少明确的方案仓库绑定。"
                    target_id = targets[0]
                if target_id is not None:
                    if not isinstance(state, TurnState) or (
                        state.execution_plan_id, state.execution_session_repo_id
                    ) != (plan_id, target_id):
                        return "步骤目标与本轮方案工作区不匹配，请按方案编号重新进入执行。"
                overlap = await count_overlapping_plans(
                    db, plan_id=plan_id, session_id=session.db_id, paths=step.write_scope,
                    session_repo_id=target_id,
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
            retrying = status == "running" and step.status == "failed"
            step.status = status
            if status == "failed":
                plan.status = "failed"
                plan.finished_at = datetime.now(UTC)
            elif retrying:
                plan.status = "executing"
                plan.finished_at = None
            plan_status = plan.status
        result = {"plan_id": plan_id, "step_id": step_id, "status": status, "plan_status": plan_status}
        if overlap:
            result["conflict_warning"] = (
                f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核写入范围和执行顺序。"
            )
        if status == "failed":
            used = attempt_number
            result.update({
                "attempts_used": used,
                "max_retries": settings.plan_step_max_retries,
                "retries_remaining": max(0, settings.plan_step_max_retries - used + 1),
                "retry_available": used <= settings.plan_step_max_retries,
            })
        return _json(result)

    return [
        build_list_plan_repositories_tool(session), create_plan, updatePlanStatus, getPlanDelivery, recordPlanStep,
    ]
