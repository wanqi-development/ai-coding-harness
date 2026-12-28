"""委派闸门：主控每次派子智能体之前，都必须先更新一次清单。

缘起：2026-10-19 真机上主控频繁直接 ``task`` —— 子智能体在跑，用户却看不到这一轮
准备做哪几步，出了问题也没有可对照的清单。提示词里写过「先写清单」，但这类**顺序**
约束只有放到执行前才拦得住。

判据是**消息区间**，不是「这一轮调用过一次」—— 2026-10-20 真机：主控第一次派 coder
前写了一次清单，coder 回来后没更新就派 reviewer；本轮级标记会放行，但清单上 coder
那一步还停在 ``in_progress``。规则按用户口径落成两条：

1. **第一次派发**：从最近一条 ``HumanMessage`` 到这次 ``task`` 之间，要有一次
   ``write_todos`` 调用；
2. **之后每次派发**：从上一次 ``task`` 的结果到这次 ``task`` 之间，要有一次新的
   ``write_todos`` 更新。

同一条 AI 消息里并行发 ``write_todos`` + ``task`` **不算**：工具调用没有先后保证，
``task`` 可能先执行；模型必须等清单结果回来再派。同一批并行派发的多个 ``task``
不算彼此的边界（它们之间没有插入清单更新的机会）。

``write_todos`` 正常返回的是 ``Command``（不是 ``ToolMessage``），所以这里数的是
**AI 消息里的 tool_call**；被边界中间件拒掉的那种会留一条 ``status="error"`` 的
``ToolMessage``，按 ``tool_call_id`` 排除。

装配表指定启用委派检查的形态，``should_load`` 将检查限定在主控。

被拦下时返回 ``ToolMessage(status="error")`` 而不是抛异常：模型看得到理由、下一步能自己
补清单，图也不会因为一次被拒的调用塌掉 —— 与 ``boundary.py`` / ``guard.py`` 同一个取舍。

这一层必须挂在 ``LoopGuardMiddleware`` **外侧**（``middleware=`` 列表里更靠前）：被拦下的
``task`` 不计入重复次数，模型补完清单后第一次派发仍是第 1 次。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from ai_coding_harness.agent.coder_target import CoderTarget, TaskGrant, active_coder_target
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.turn_context import current_plan, current_task, current_turn
from ai_coding_harness.core.stream import TASK_TOOL, TODO_TOOL, subagent_name
from ai_coding_harness.core.tool_errors import tool_error
from ai_coding_harness.db import Database
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.server.pull_tracking import refresh_task_pulls

logger = logging.getLogger(__name__)


class DelegationGateMiddleware(AgentMiddleware, MiddlewareProvider):
    """主控专用：每次 ``task`` 之前都必须有一段新的 ``write_todos``。"""

    def __init__(self, database: Database | None = None, settings=None):
        self._settings = settings
        self._database = database

    @classmethod
    def build(cls, context: MiddlewareContext) -> DelegationGateMiddleware:
        return cls(context.services.database, context.settings)

    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.is_main

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call = request.tool_call
        name = str(call.get("name") or "")
        if name != TASK_TOOL:
            return await handler(request)

        role = subagent_name(call.get("args"))
        if role == "coder" and (reason := _coder_binding_error()):
            return ToolMessage(
                content=reason, name=name, tool_call_id=call.get("id") or "", status="error",
            )

        messages = _messages(request.state)
        if messages and not _todo_updated_since_boundary(messages, str(call.get("id") or "")):
            logger.warning(
                "委派闸门拦下 `task`：这一段还没有新的 `write_todos`，不派子智能体",
                extra={"agent": MAIN_AGENT},
            )
            return ToolMessage(
                content=tool_error("TODO_REQUIRED", "当前委派缺少本阶段最新的待办清单。"),
                name=name,
                tool_call_id=call.get("id") or "",
                status="error",
            )

        if role == "coder":
            current_call_id = str(call.get("id") or "")
            if any(
                isinstance(message, AIMessage)
                and _is_current_call(message, current_call_id)
                and any(
                    sibling["name"] == TASK_TOOL and subagent_name(sibling["args"]) == "planner"
                    for sibling in message.tool_calls
                )
                for message in messages
            ):
                return ToolMessage(
                    content=tool_error("INVALID_TOOL_BATCH", "规划与实施不能在同一次委派中开始。"),
                    name=name,
                    tool_call_id=current_call_id,
                    status="error",
                )
            try:
                turn = current_turn()
                target = TaskGrant.capture(turn) if turn.opened_task else CoderTarget.capture(turn)
                if self._database is not None:
                    if self._settings is not None and isinstance(target, CoderTarget):
                        await refresh_task_pulls(self._database, turn.session, task_id=target.task.task_id,
                                                 settings=self._settings)
                    await target.verify(self._database, turn.session)
                    if target != type(target).capture(turn):
                        raise ValueError("核验期间委派目标已变化。")
            except ValueError as exc:
                return ToolMessage(
                    content=tool_error("TARGET_MISMATCH", str(exc)), name=name, tool_call_id=current_call_id, status="error",
                )
            token = active_coder_target.set(target)
            try:
                return await handler(request)
            finally:
                active_coder_target.reset(token)
        return await handler(request)


def _coder_binding_error() -> str | None:
    turn = current_turn()
    if turn and turn.task_closed:
        return tool_error("TASK_CLOSED", "任务已结束。")
    state = current_plan()
    if state is not None and state.awaiting_confirmation_id is not None:
        return tool_error("PLAN_CONFIRMATION_REQUIRED", f"方案 #{state.awaiting_confirmation_id} 等待用户确认，本轮未派发 coder。")
    if turn and turn.opened_task and turn.task_id:
        return None
    task = current_task()
    if task is None or task.task_id is None:
        return tool_error("TASK_REQUIRED", "当前操作需要绑定代码任务。")
    if task.operation == "verify":
        return tool_error("PLAN_READ_ONLY", "当前仅授权 verify 验证，本轮未派发 coder。")
    return None


def _messages(state: Any) -> list[Any]:
    """``ToolCallRequest.state`` 里的消息列表（dict 与带属性的状态对象都认）。"""
    raw = (
        state.get("messages")
        if isinstance(state, dict)
        else getattr(state, "messages", None)
    )
    return list(raw or [])


def _is_current_call(msg: Any, call_id: str) -> bool:
    """这条 AI 消息是不是「带着当前 task 调用的那一条」。"""
    if not isinstance(msg, AIMessage):
        return False
    return any(str(tc.get("id") or "") == call_id for tc in (msg.tool_calls or []))


def _todo_updated_since_boundary(messages: list[Any], current_call_id: str) -> bool:
    """从最近边界（HumanMessage / 上一次 task 结果）到当前 task 之间，有没有清单更新。

    反向扫，边界之前的东西一律不看。当前 AI 消息整条跳过 —— 同一条消息里并行的
    ``write_todos`` 不算（执行顺序没有保证）。
    """
    task_call_ids: set[str] = set()
    failed_ids: set[str] = set()
    current_ai = next(
        (msg for msg in messages if _is_current_call(msg, current_call_id)), None
    )
    current_batch_tasks = (
        {
            str(tc.get("id") or "")
            for tc in (current_ai.tool_calls or [])
            if tc.get("name") == TASK_TOOL
        }
        if isinstance(current_ai, AIMessage)
        else set()
    )

    for msg in messages:
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls or []:
                if tc.get("name") == TASK_TOOL:
                    task_call_ids.add(str(tc.get("id") or ""))
        elif isinstance(msg, ToolMessage) and msg.status == "error":
            failed_ids.add(str(msg.tool_call_id or ""))

    seen_todo = False
    for msg in reversed(messages):
        if _is_current_call(msg, current_call_id):
            continue
        if isinstance(msg, HumanMessage):
            return seen_todo
        if (
            isinstance(msg, ToolMessage)
            and str(msg.tool_call_id or "") in task_call_ids
            and str(msg.tool_call_id or "") not in current_batch_tasks
        ):
            # 同一批并行派发的 task 结果不算边界：它们之间没有插入清单更新的机会。
            return seen_todo
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls or []:
                if (
                    tc.get("name") == TODO_TOOL
                    and str(tc.get("id") or "") not in failed_ids
                ):
                    seen_todo = True
    return seen_todo
