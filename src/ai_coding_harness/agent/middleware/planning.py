"""Keep planner drafts and step contents out of the main agent's history."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.core.stream import TASK_TOOL, subagent_name
from ai_coding_harness.db import Database, dao
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.context import get_configurable, get_redact_terms
from ai_coding_harness.tools.plan import PlanContext
from ai_coding_harness.tools.structured_plan import PLANNER_TOOLS

_LEGACY_PLAN_TOOLS = frozenset((*PLANNER_TOOLS, "storePlan", "get_unexecuted_plan", "readPlanStep"))
_PLAN_REFERENCE_NOTICE = "方案内容见方案记录。"


class PlanningMiddleware(AgentMiddleware):
    """Replace the planner's free-text return with a bounded report and verified reference."""

    def __init__(self, database: Database | None = None, ctx: PlanContext | None = None) -> None:
        self._database = database
        self._context = ctx
        # A turn may issue multiple task calls together. Each planner report belongs to one call.
        self._planner_lock = asyncio.Lock()

    async def abefore_agent(self, state: dict[str, Any], runtime: Any) -> dict | None:
        pending = []
        planning_calls = set()
        for message in state.get("messages") or ():
            if not isinstance(message, AIMessage):
                continue
            calls = []
            found = False
            for call in message.tool_calls:
                if call["name"] not in _LEGACY_PLAN_TOOLS:
                    calls.append(call)
                    continue
                found = True
                if call.get("id"):
                    planning_calls.add(call["id"])
                plan_id = call["args"].get("plan_id")
                calls.append({**call, "args": {"plan_id": plan_id} if isinstance(plan_id, int) else {}})
            if found and message.id and (
                calls != message.tool_calls or message.content != _PLAN_REFERENCE_NOTICE
                or message.additional_kwargs or message.invalid_tool_calls
            ):
                pending.append(message.model_copy(update={
                    "tool_calls": calls,
                    "invalid_tool_calls": [],
                    "content": _PLAN_REFERENCE_NOTICE,
                    "additional_kwargs": {},
                }))
        for message in state.get("messages") or ():
            if (
                isinstance(message, ToolMessage) and message.id
                and (message.name in _LEGACY_PLAN_TOOLS or message.tool_call_id in planning_calls)
                and (
                    message.content != _PLAN_REFERENCE_NOTICE or message.artifact is not None
                    or message.additional_kwargs
                )
            ):
                pending.append(message.model_copy(update={
                    "content": _PLAN_REFERENCE_NOTICE,
                    "artifact": None,
                    "additional_kwargs": {},
                }))
        return {"messages": pending} if pending else None

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call = request.tool_call
        if call.get("name") != TASK_TOOL or subagent_name(call.get("args")) != "planner":
            return await handler(request)
        async with self._planner_lock:
            state = get_configurable("turn_state")
            if isinstance(state, TurnState):
                state.planning_plan_id = None
                state.planning_report = None
            result = await handler(request)
            report: dict[str, Any] = {}
            if isinstance(state, TurnState):
                report.update(state.planning_report or {})
                if state.planning_plan_id is not None and self._database and self._context:
                    async with self._database.session() as db:
                        reference = await dao.get_plan_reference(
                            db, session_id=self._context.session_db_id, plan_id=state.planning_plan_id,
                        )
                    report.update(reference or {})
            if not report:
                report["summary"] = "planner 未提交规划摘要，请核对本次方案操作是否完成。"
            response = ToolMessage(
                content=redact(json.dumps(report, ensure_ascii=False), get_redact_terms()),
                name=TASK_TOOL,
                tool_call_id=call.get("id") or "",
                status=getattr(result, "status", "success"),
            )
            if isinstance(result, Command):
                return Command(update={"messages": [response]})
            return response
