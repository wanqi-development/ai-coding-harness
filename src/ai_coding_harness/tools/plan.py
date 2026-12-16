"""方案查询、状态管理与分步方案工具装配。

planner 维护方案。主 Agent 读取指定方案清单并交给 coder，coder 按步骤编号读取正文和回报证据。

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

from ai_coding_harness.agent.turn_context import current_task
from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import git_approvals
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.dao.plan_conflicts import count_overlapping_plans
from ai_coding_harness.db.models import PlanStep
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.context import get_configurable
from ai_coding_harness.tools.structured_plan import build_structured_plan_tools, format_manifest

_PLAN_CLOSE_OPTIONS = [
    {"id": "deny", "label": "保留方案", "tone": "safe"},
    {"id": "allow", "label": "确认关闭方案", "tone": "danger"},
]


class PlanCloseError(ValueError):
    """The plan or its suspended execution no longer matches the confirmation."""


class PlanReferenceArgs(BaseModel):
    plan_id: int | None = Field(default=None, description="本会话的方案编号，省略时读取当前方案引用。")


class DeletePlanArgs(BaseModel):
    plan_id: int = Field(description="需要用户确认关闭的方案编号。")


class GetPlanArgs(BaseModel):
    plan_id: int | None = Field(default=None, gt=0, description="查询的方案编号。省略时读取本会话最新方案。")
    key: Literal["content", "steps"] = Field(default="content", description="content 读取全局正文和状态；steps 读取步骤清单或指定步骤。")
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
            return "Coding 主控只能查询方案全局正文，步骤由 Coder 或 Planner 读取。"
        if step_id is not None and key != "steps":
            return "只有 key=steps 时才能指定 step_id。"

        state = get_configurable("turn_state")
        bound = current_task()
        execution_plan_id = bound.plan_id if bound else None
        if reader == "coder" and execution_plan_id is not None:
            if plan_id not in (None, execution_plan_id):
                return "只能查询本轮绑定方案的步骤。"
            plan_id = execution_plan_id
        async with database.session() as db:
            plan = (await dao.get_latest_plan(db, session_id=session.db_id, include_drafts=reader == "planner")
                    if plan_id is None else
                    await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id))
            if plan is None:
                return "未找到本会话的方案。"
            if key == "content":
                if isinstance(state, TurnState) and reader == "coding":
                    state.plan_id = plan.id
                return json.dumps({
                    "plan_id": plan.id, "title": plan.title, "status": plan.status,
                    "content": plan.content, "parallel_execution": getattr(plan, "parallel_execution", False),
                }, ensure_ascii=False)
            if getattr(plan, "format_version", 1) != structured.STRUCTURED_FORMAT:
                return json.dumps({"plan_id": plan.id, "steps": plan.steps or []}, ensure_ascii=False)
            if reader == "coder" and plan.status not in {"pending", "executing", "done", "failed"}:
                return "未找到本会话已确认且可执行的分步方案。"
            if step_id is None:
                return await format_manifest(db, plan, max_step_retries=settings.plan_step_max_retries)
            step = await db.get(PlanStep, (plan.id, step_id))
            if step is None:
                return "未找到指定步骤。"
            binding = bound.session_repo_id if bound else None
            if reader == "coder" and binding is not None and step.session_repo_id not in (None, binding):
                return "该步骤不属于本轮绑定的仓库。"
            upstream = await structured.upstream_results(db, plan.id, step.depends_on)
            if reader == "coder" and (missing := sorted(set(step.depends_on) - upstream.keys())):
                return f"前置步骤尚未验收：{', '.join(missing)}。"
            overlap = await count_overlapping_plans(
                db, plan_id=plan.id, session_id=session.db_id, paths=step.write_scope,
                session_repo_id=step.session_repo_id,
            )
            return json.dumps({
                "plan_id": plan.id, "step_id": step_id, "goal": step.goal, "depends_on": step.depends_on,
                "status": step.status, "write_scope": step.write_scope, "session_repo_id": step.session_repo_id,
                "content_md": step.content_md, "done_criteria": step.done_criteria,
                "upstream": upstream, "evidence": step.evidence or {},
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
        state = get_configurable("turn_state")
        if (
            isinstance(state, TurnState) and reference
            and reference["status"] == structured.AWAITING_CONFIRMATION
        ):
            state.awaiting_plan_confirmation_id = int(reference["plan_id"])
        return json.dumps(reference, ensure_ascii=False)

    @tool(args_schema=DeletePlanArgs)
    async def deletePlan(plan_id: int, runtime: ToolRuntime = None) -> str:  # type: ignore[assignment]
        """删除方案（**软删**：状态改为 closed；方案行保留，聊天进度入口同步移除）。

        用户明确要求关闭指定方案时调用。工具暂停运行并请求用户确认，确认后才关闭。

        Args:
            plan_id: 方案 ID。
        """
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None:
                return f"未找到方案 {plan_id}（或它不属于本会话）。"
            if plan.status == "closed":
                return f"方案 {plan_id} 之前已经删过（closed）。"
            if plan.status == "superseded":
                return f"方案 {plan_id} 已被新方案替代（superseded），无需删除。"
            allowed = {"draft", structured.AWAITING_CONFIRMATION, "pending", "done", "failed"}
            if get_configurable("allow_stopped_plan_close") is True:
                allowed.add("executing")
            if plan.status not in allowed:
                return "当前方案状态不允许关闭，请先结束执行。"
            thread_id = get_configurable("thread_id")
            call_id = getattr(runtime, "tool_call_id", None)
            if not thread_id or not call_id:
                return "关闭方案需要用户确认，请在会话中发起关闭。"
            git_id = get_configurable("plan_close_git_approval")
            reason = "关闭后将移除聊天进度卡片，保留方案正文和步骤记录。"
            if git_id is not None:
                reason += "此方案的待审批 Git 操作也会取消。"
            approval = await dao.create_or_get_approval(
                db, session_id=session.db_id,
                request_hash=hashlib.sha256(repr((thread_id, call_id, "deletePlan", plan_id)).encode()).hexdigest(),
                tool_call_id=call_id, command="", action=git_approvals.PLAN_DELETE_ACTION,
                risk="plan_close", options=_PLAN_CLOSE_OPTIONS,
                details={
                    "plan_id": plan_id, "plan_title": plan.title or "实施方案", "reason": reason,
                    "_plan_status": plan.status, "_plan_updated_at": plan.updated_at.isoformat(),
                    "_git_approval_id": git_id, "_turn": get_configurable("git_approval_turn"),
                },
                expires_at=datetime.now(UTC) + timedelta(minutes=10),
            )
            await db.refresh(approval)
            payload = dao.approval_payload(approval)

        response = interrupt(payload)
        if response != {"approval_id": payload["approval_id"], "choice": "allow"}:
            return f"方案 {plan_id} 已保留，关闭未确认。"

        try:
            async with database.session() as db:
                # PostgreSQL also locks the plan row.
                if not await dao.consume_approval(db, session_id=session.db_id, approval_id=approval.id):
                    return "关闭确认已失效，请重新发起。"
                plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
                if (
                    plan is None or plan.status != approval.details["_plan_status"]
                    or plan.updated_at.isoformat() != approval.details["_plan_updated_at"]
                ):
                    return "方案状态已变化，请重新发起关闭确认。"
                if git_id := approval.details.get("_git_approval_id"):
                    pending = await dao.get_approval(db, session_id=session.db_id, approval_id=git_id)
                    if (
                        pending is None or git_approvals.paused_git_plan_id(pending) != plan_id
                        or not await git_approvals.abandon_plan_git_approval(db, row=pending)
                    ):
                        raise PlanCloseError("原 Git 审批已变化，请刷新后重新关闭方案。")
                await dao.set_plan_status(db, plan_id, "closed", session_id=session.db_id)
                await dao.delete_plan_record(db, session_id=session.db_id, plan_id=plan_id)
        except PlanCloseError as exc:
            return str(exc)
        state = get_configurable("turn_state")
        if isinstance(state, TurnState):
            state.closed_plan_ids.append(plan_id)
        return f"方案 {plan_id} 已删除（状态改为 closed）。"

    return [
        get_plan, getPlanReference, deletePlan,
        *build_structured_plan_tools(database, session, settings, can_publish=reader == "planner"),
    ]
