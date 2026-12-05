"""方案查询、状态管理与分步方案工具装配。

planner 维护方案。主 Agent 读取指定方案清单并交给 coder，coder 按步骤编号读取正文和回报证据。

工具按会话构建（闭包捕获会话上下文），模型无需传 owner/repo/session_id；每个写操作都带
``session_id`` 限定，模型给的 plan_id 若来自别的会话会落到「未找到」。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, tool
from langgraph.types import interrupt
from sqlalchemy import select

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import git_approvals
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.models import PlanStep
from ai_coding_harness.tools.context import get_configurable
from ai_coding_harness.tools.structured_plan import build_structured_plan_tools, format_manifest


@dataclass(frozen=True)
class PlanContext:
    """方案工具绑定的会话上下文。"""

    session_db_id: int  # sessions.id（内部主键）
    owner: str
    repo: str
    max_step_retries: int = 3


_PLAN_CLOSE_OPTIONS = [
    {"id": "deny", "label": "保留方案", "tone": "safe"},
    {"id": "allow", "label": "确认关闭方案", "tone": "danger"},
]


class PlanCloseError(ValueError):
    """The plan or its suspended execution no longer matches the confirmation."""


def _format_plan(plan) -> str:
    lines = [f"# 方案（plan_id={plan.id}，状态={plan.status}）"]
    if plan.title:
        lines.append(f"标题：{plan.title}")
    lines.append("")
    lines.append(plan.content or "(无正文)")
    if plan.steps:
        lines.append("")
        lines.append("## 步骤")
        for i, step in enumerate(plan.steps, 1):
            if isinstance(step, dict):
                goal = step.get("goal", "")
                files = step.get("files")
                done = step.get("done_criteria", "")
                status = step.get("status", "pending")
                lines.append(f"{i}. [{status}] {goal}")
                if files:
                    lines.append(f"   - 涉及文件：{files}")
                if done:
                    lines.append(f"   - 完成标准：{done}")
            else:
                lines.append(f"{i}. {step}")
    return "\n".join(lines)


def build_plan_tools(database: Database, ctx: PlanContext) -> list[BaseTool]:
    """构建方案工具（绑定给定会话上下文）。"""

    @tool
    async def getPlan(plan_id: int | None = None) -> str:
        """查看方案：给 plan_id 取那一条，不给则取本会话最新的一份（含已删除的）。

        Args:
            plan_id: 方案 ID（发布方案时返回的编号）。不传就取最新。
        """
        async with database.session() as db:
            if plan_id is None:
                plan = await dao.get_latest_plan(db, session_id=ctx.session_db_id)
            else:
                plan = await dao.get_plan(
                    db, session_id=ctx.session_db_id, plan_id=plan_id
                )
            if getattr(plan, "format_version", 1) == structured.STRUCTURED_FORMAT:
                rows = await structured.list_plan_steps(db, plan.id)
                return structured.plan_document(plan, rows)
        if plan is None:
            if plan_id is None:
                return "本会话还没有方案。"
            return f"未找到方案 {plan_id}（或它不属于本会话）。"
        return _format_plan(plan)

    @tool
    async def getPlanReference(plan_id: int | None = None) -> str:
        """查询方案编号、标题和状态。省略编号时读取当前方案的引用。"""
        async with database.session() as db:
            reference = await dao.get_plan_reference(
                db, session_id=ctx.session_db_id, plan_id=plan_id,
            )
        state = get_configurable("turn_state")
        if (
            isinstance(state, TurnState) and reference
            and reference["status"] == structured.AWAITING_CONFIRMATION
        ):
            state.awaiting_plan_confirmation_id = int(reference["plan_id"])
        return json.dumps(reference, ensure_ascii=False)

    @tool
    async def planExists(plan_id: int) -> bool:
        """按 id 判定这份方案**还能不能拿去实施**：存在、且状态是 pending → ``True``。

        方案正文是大对象（实测一份一万字），而主控在派 coder 之前要确认的只有一件事：
        这份方案还在、还没被执行过。所以这个工具**只回一个布尔、不拉正文** ——
        主 Agent 读取权威执行清单并传给 coder，coder 再按步骤编号读取详细正文。

        ``False`` 的四种情形：方案不存在 / 不属于本会话、已软删（closed）、
        已被新方案替代（superseded）、已执行完（done）。

        Args:
            plan_id: 方案 ID（要核对的方案编号）。
        """
        async with database.session() as db:
            status = await dao.plan_status(
                db, session_id=ctx.session_db_id, plan_id=plan_id
            )
        return status == "pending"

    @tool
    async def deletePlan(plan_id: int, runtime: ToolRuntime = None) -> str:  # type: ignore[assignment]
        """删除方案（**软删**：状态改为 closed；方案行保留，聊天进度入口同步移除）。

        用户明确要求关闭指定方案时调用。工具暂停运行并请求用户确认，确认后才关闭。

        Args:
            plan_id: 方案 ID。
        """
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=ctx.session_db_id, plan_id=plan_id)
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
                db, session_id=ctx.session_db_id,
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
                # Consuming first serializes SQLite writers; PostgreSQL also locks the plan row.
                if not await dao.consume_approval(db, session_id=ctx.session_db_id, approval_id=approval.id):
                    return "关闭确认已失效，请重新发起。"
                plan = await dao.get_plan(db, session_id=ctx.session_db_id, plan_id=plan_id, for_update=True)
                if (
                    plan is None or plan.status != approval.details["_plan_status"]
                    or plan.updated_at.isoformat() != approval.details["_plan_updated_at"]
                ):
                    return "方案状态已变化，请重新发起关闭确认。"
                if git_id := approval.details.get("_git_approval_id"):
                    pending = await dao.get_approval(db, session_id=ctx.session_db_id, approval_id=git_id)
                    if (
                        pending is None or git_approvals.paused_git_plan_id(pending) != plan_id
                        or not await git_approvals.abandon_plan_git_approval(db, row=pending)
                    ):
                        raise PlanCloseError("原 Git 审批已变化，请刷新后重新关闭方案。")
                await dao.set_plan_status(db, plan_id, "closed", session_id=ctx.session_db_id)
                await dao.delete_plan_record(db, session_id=ctx.session_db_id, plan_id=plan_id)
        except PlanCloseError as exc:
            return str(exc)
        state = get_configurable("turn_state")
        if isinstance(state, TurnState):
            state.closed_plan_ids.append(plan_id)
        return f"方案 {plan_id} 已删除（状态改为 closed）。"

    @tool
    async def get_unexecuted_plan(plan_id: int | None = None) -> str:
        """由主 Agent 按用户确认的 plan_id 读取全局约束和步骤依赖清单。"""
        async with database.session() as db:
            if plan_id is None:
                plan = await dao.get_unexecuted_plan(db, session_id=ctx.session_db_id)
            else:
                plan = await dao.get_plan(db, session_id=ctx.session_db_id, plan_id=plan_id)
            is_structured = getattr(plan, "format_version", 1) == structured.STRUCTURED_FORMAT
            if plan is None or not (
                plan.status == "pending"
                or (plan_id is not None and plan.status == "executing")
                or (plan_id is not None and is_structured and plan.status == "failed")
            ):
                return "没有未执行的方案。"
            state = get_configurable("turn_state")
            if isinstance(state, TurnState):
                state.plan_id = plan.id
            if is_structured:
                return await format_manifest(
                    db, plan, max_step_retries=ctx.max_step_retries,
                )
            return _format_plan(plan)

    @tool
    async def confirmRevisedPlan(plan_id: int) -> str:
        """按用户偏好确认刚发布的修订版。调用前须核对修订仍在原方案的实施授权范围内。"""
        state = get_configurable("turn_state")
        if not isinstance(state, TurnState) or not state.auto_confirm_plan_revision:
            return f"请用户回复「确认实施 #{plan_id}」。"
        source_id = state.confirmed_plan_id
        if source_id is None or state.awaiting_plan_confirmation_id != plan_id:
            return f"本轮未获授权自动确认此修订版，请用户回复「确认实施 #{plan_id}」。"
        async with database.session() as db:
            plan = await dao.get_latest_plan(db, session_id=ctx.session_db_id)
            if plan is None or plan.id != plan_id or plan.replaces_plan_id != source_id:
                return "请核对本会话最新修订版和本轮已获授权的原方案编号。"
            if not await structured.confirm_plan(db, session_id=ctx.session_db_id, plan_id=plan_id):
                return "修订版状态已变化，请重新核对后再派发。"

        state.plan_id = state.confirmed_plan_id = plan_id
        state.awaiting_plan_confirmation_id = None
        return f"修订版 #{plan_id} 已按用户偏好确认，状态为 pending。"

    @tool
    async def updatePlanStatus(plan_id: int, status: str) -> str:
        """更新方案整体状态，由主 Agent 在派发 coder 前和收集结果后调用。

        Args:
            plan_id: 方案 ID（get_unexecuted_plan 返回结果里带）。
            status: 新状态，取值 executing / done / failed。
        """
        if status not in ("executing", "done", "failed"):
            return f"非法状态：{status}（应为 executing / done / failed）"
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=ctx.session_db_id, plan_id=plan_id)
            if plan is None:
                return "未找到本会话的方案。"
            if getattr(plan, "format_version", 1) == structured.STRUCTURED_FORMAT:
                if plan.status == status:
                    return f"方案 {plan_id} 已处于 {status} 状态。"
                expected = ("pending",) if status == "executing" else ("executing",)
                if not await structured.lock_structured_plan(
                    db, session_id=ctx.session_db_id, plan_id=plan_id, statuses=expected
                ):
                    return "当前方案状态不允许此操作，请先确认方案或核对执行状态。"
                if status == "done":
                    remaining = await db.scalar(
                        select(PlanStep.step_id)
                        .where(PlanStep.plan_id == plan_id, PlanStep.status != "done")
                        .limit(1)
                    )
                    if remaining is not None:
                        return f"还有步骤未验收（{remaining}），无法完成方案。"
                if status == "failed":
                    running = await db.scalar(
                        select(PlanStep.step_id)
                        .where(PlanStep.plan_id == plan_id, PlanStep.status == "running")
                        .limit(1)
                    )
                    if running is not None:
                        return f"请先记录正在执行的步骤 {running} 的结果和失败原因。"
            await dao.set_plan_status(db, plan_id, status, session_id=ctx.session_db_id)
        state = get_configurable("turn_state")
        if isinstance(state, TurnState):
            state.plan_id = plan_id
        return f"方案 {plan_id} 状态已更新为 {status}。"

    return [
        getPlan,
        getPlanReference,
        planExists,
        deletePlan,
        get_unexecuted_plan,
        confirmRevisedPlan,
        updatePlanStatus,
        *build_structured_plan_tools(database, ctx),
    ]
