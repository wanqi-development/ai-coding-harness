"""方案查询、状态管理与分步方案工具装配。

planner 维护方案。主 Agent 读取方案概要并将编号交给 coder，coder 按步骤编号读取正文和回报证据。

工具按会话构建（闭包捕获会话上下文），模型无需传 owner/repo/session_id；每个写操作都带
``session_id`` 限定，模型给的 plan_id 若来自别的会话会落到「未找到」。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Literal

from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, tool
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from ai_coding_harness.agent.turn_context import current_plan, current_task, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.core.interrupts import InterruptKind
from ai_coding_harness.core.tool_errors import invalid_arguments, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.dao.plan_conflicts import count_overlapping_plans
from ai_coding_harness.db.models import PlanStep
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.interrupts.handlers import (
    PLAN_DELETE_ACTION,
)
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.context import get_configurable
from ai_coding_harness.tools.structured_plan import (
    build_structured_plan_tools,
    can_resume_step,
    format_manifest,
)

_PLAN_CLOSE_OPTIONS = [
    {"id": "deny", "label": "保留方案", "tone": "safe"},
    {"id": "allow", "label": "确认关闭方案", "tone": "danger"},
]


class PlanReferenceArgs(BaseModel):
    plan_id: int | None = Field(default=None, description="本会话的方案编号，省略时读取当前方案引用。")


class DeletePlanArgs(BaseModel):
    plan_id: int = Field(description="需要用户确认关闭的方案编号。")


class GetPlanArgs(BaseModel):
    plan_id: int | None = Field(default=None, gt=0, description="查询的方案编号。省略时读取本会话最新方案。")
    key: Literal["content", "steps"] = Field(default="content", description="content 读取方案概要和状态，Planner/Coder 可读取全局正文；steps 读取步骤清单或指定步骤。")
    step_id: str | None = Field(default=None, description="仅 key=steps 可填。省略时读取步骤清单和可执行项。")


def build_plan_tools(
    database: Database, session: Session, settings: Settings, *,
    reader: Literal["planner", "coding", "coder"] = "planner",
) -> list[BaseTool]:
    """构建绑定会话和读取权限的方案工具。"""

    @tool(args_schema=GetPlanArgs)
    async def get_plan(
        plan_id: int | None = None, key: Literal["content", "steps"] = "content", step_id: str | None = None,
    ) -> str:
        """查看方案正文，或在有权限时查看步骤清单与单步详情。"""
        if key == "steps" and reader == "coding":
            return tool_error("PLAN_READ_BLOCKED", "Coding 主控只能查询方案概要，步骤由 Coder 或 Planner 读取。")
        if step_id is not None and key != "steps":
            return tool_error("PLAN_READ_BLOCKED", "只有 key=steps 时才能指定 step_id。")

        state = current_plan()
        bound = current_task()
        turn = current_turn()
        execution_plan_id = bound.plan_id if bound else (turn.opened_task.get("plan_id") if turn else None)
        if reader == "coder" and state and state.confirmed_plan_id is not None:
            if execution_plan_id not in (None, state.confirmed_plan_id):
                return tool_error("PLAN_READ_BLOCKED", "工作区与本轮确认的方案不一致。")
            execution_plan_id = state.confirmed_plan_id
        if reader == "coder" and execution_plan_id is not None:
            if plan_id not in (None, execution_plan_id):
                return tool_error("PLAN_READ_BLOCKED", "只能查询本轮绑定方案的步骤。")
            plan_id = execution_plan_id
        async with database.session() as db:
            plan = (await dao.get_latest_plan(db, session_id=session.db_id, include_drafts=reader == "planner")
                    if plan_id is None else
                    await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id))
            if plan is None:
                return tool_error("PLAN_NOT_FOUND", "未找到本会话的方案。")
            if reader == "coder" and plan.status not in {"pending", "executing", "done", "failed"}:
                return tool_error("PLAN_READ_BLOCKED", "未找到本会话已确认且可执行的分步方案。")
            if key == "content":
                if state is not None and reader == "coding":
                    state.plan_id = plan.id
                if reader == "coding":
                    structured_plan = getattr(plan, "format_version", 1) == structured.STRUCTURED_FORMAT
                    return json.dumps({
                        "plan_id": plan.id, "title": plan.title, "status": plan.status,
                        "summary": getattr(plan, "summary", None) or plan.title,
                        **({"progress": await structured.progress(db, plan.id)} if structured_plan else {}),
                    }, ensure_ascii=False)
                return json.dumps({
                    "summary": getattr(plan, "summary", None) or plan.title,
                    "plan_id": plan.id, "title": plan.title, "status": plan.status,
                    "content": plan.content, "parallel_execution": getattr(plan, "parallel_execution", False),
                }, ensure_ascii=False)
            if getattr(plan, "format_version", 1) != structured.STRUCTURED_FORMAT:
                return json.dumps({"plan_id": plan.id, "steps": plan.steps or []}, ensure_ascii=False)
            if step_id is None:
                return await format_manifest(db, plan, settings=settings)
            step = await db.get(PlanStep, (plan.id, step_id))
            if step is None:
                return tool_error("STEP_NOT_FOUND", "未找到指定步骤。")
            binding = bound.session_repo_id if bound else None
            if reader == "coder" and binding is not None and step.session_repo_id not in (None, binding):
                return tool_error("PLAN_READ_BLOCKED", "该步骤不属于本轮绑定的仓库。")
            upstream = await structured.upstream_results(db, plan.id, step.depends_on)
            if reader == "coder" and (missing := sorted(set(step.depends_on) - upstream.keys())):
                return tool_error("PLAN_READ_BLOCKED", f"前置步骤尚未验收：{', '.join(missing)}。")
            overlap = await count_overlapping_plans(
                db, plan_id=plan.id, session_id=session.db_id, paths=step.write_scope,
                session_repo_id=step.session_repo_id,
            )
            can_resume = False
            legacy_unbound = False
            if reader == "coder" and plan.status == "executing" and step.status == "running":
                can_resume = await can_resume_step(db, step, bound, session_id=session.db_id)
                legacy_unbound = (
                    bound is None and step.session_repo_id is None and not (step.evidence or {}).get("claim")
                )
            return json.dumps({
                "plan_id": plan.id, "step_id": step_id, "goal": step.goal, "depends_on": step.depends_on,
                "status": step.status, "write_scope": step.write_scope, "session_repo_id": step.session_repo_id,
                "content_md": step.content_md, "done_criteria": step.done_criteria,
                "read_scope": step.read_scope or [], "upstream": upstream,
                "evidence": {k: v for k, v in (step.evidence or {}).items() if k in ("checks", "artifacts", "failure_reason")},
                **({"resume_action": "resume"} if can_resume and bound is not None and bound.task_id is not None else {}),
                **({"execution_token": step.execution_token}
                   if step.execution_token and (can_resume or legacy_unbound) else {}),
                **({"conflict_warning": f"同仓库有 {overlap} 个其他活动方案可能重叠，请复核写入范围。"}
                   if overlap else {}),
            }, ensure_ascii=False)

    @tool(args_schema=PlanReferenceArgs)
    async def getPlanReference(plan_id: int | None = None) -> str:
        """查询方案编号、标题和状态。省略编号时读取当前方案的引用。"""
        async with database.session() as db:
            reference = await dao.get_plan_reference(
                db, session_id=session.db_id, plan_id=plan_id,
            )
        return json.dumps(reference, ensure_ascii=False)

    @tool(args_schema=DeletePlanArgs)
    async def deletePlan(plan_id: int, runtime: ToolRuntime = None) -> str:  # type: ignore[assignment]
        """删除方案（**软删**：状态改为 closed；方案行保留，原链接保留并显示删除状态）。

        用户明确要求关闭指定方案时调用。工具暂停运行并请求用户确认，确认后才关闭。

        Args:
            plan_id: 方案 ID。
        """
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None:
                return tool_error("PLAN_NOT_FOUND", f"未找到方案 {plan_id}（或它不属于本会话）。")
            if plan.status == "closed":
                return f"方案 {plan_id} 之前已经删过（closed）。"
            if plan.status == "superseded":
                return f"方案 {plan_id} 已被新方案替代（superseded），无需删除。"
            allowed = {"draft", structured.AWAITING_CONFIRMATION, "pending", "done", "failed"}
            if get_configurable("allow_stopped_plan_close") is True:
                allowed.add("executing")
            if plan.status not in allowed:
                return tool_error("PLAN_CLOSE_BLOCKED", "当前方案状态不允许关闭。")
            thread_id = get_configurable("thread_id")
            call_id = getattr(runtime, "tool_call_id", None)
            if not thread_id or not call_id:
                return tool_error("PLAN_CLOSE_BLOCKED", "关闭方案需要用户确认。")
            reason = "关闭后将移除聊天进度卡片，保留方案正文和步骤记录。"
            approval = await interrupts.create_request(
                db, session_id=session.db_id, kind=InterruptKind.PLAN_CLOSE, thread_id=thread_id,
                request_hash=hashlib.sha256(repr((thread_id, call_id, "deletePlan", plan_id)).encode()).hexdigest(),
                tool_call_id=call_id, command="", action=PLAN_DELETE_ACTION,
                risk="plan_close", options=_PLAN_CLOSE_OPTIONS,
                details={
                    "plan_id": plan_id, "plan_title": plan.title or "实施方案", "reason": reason,
                    "_plan_status": plan.status, "_plan_updated_at": plan.updated_at.isoformat(),
                },
                expires_at=datetime.now(UTC) + timedelta(minutes=10),
            )
            await db.refresh(approval)
            payload = interrupts.graph_payload(approval)

        response = interrupt(payload)
        if response != {"approval_id": payload["approval_id"], "choice": "allow"}:
            return tool_error("PLAN_CLOSE_BLOCKED", f"方案 {plan_id} 已保留，关闭未确认。")

        async with database.session() as db:
            # PostgreSQL also locks the plan row.
            if not await interrupts.consume_decision(db, row=approval, decision="allow"):
                return tool_error("PLAN_CLOSE_BLOCKED", "关闭确认已失效。")
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
            if (
                plan is None or plan.status != interrupts.details_for(approval)["_plan_status"]
                or plan.updated_at.isoformat() != interrupts.details_for(approval)["_plan_updated_at"]
            ):
                return tool_error("PLAN_CLOSE_BLOCKED", "方案状态已变化。")
            visible = plan.status != "draft"
            changed = await dao.set_plan_status(db, plan_id, "closed", session_id=session.db_id)
        context = current_turn()
        events = context.events if context else get_configurable("turn_events")
        if visible and changed and events is not None:
            events.plan_changed(plan_id)
        return f"方案 {plan_id} 已删除（状态改为 closed）。"

    for item in (get_plan, getPlanReference, deletePlan):
        item.handle_validation_error = invalid_arguments
    return [
        get_plan, getPlanReference, deletePlan,
        *build_structured_plan_tools(database, session, settings, can_publish=reader == "planner", can_adjust=reader == "coder"),
    ]
