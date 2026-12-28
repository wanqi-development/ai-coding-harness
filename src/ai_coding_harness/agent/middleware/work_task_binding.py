"""Expose repository business capabilities and guide missing target binding."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import SystemMessage, ToolMessage
from langgraph.types import Command

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.core.tool_errors import tool_error
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.work_tasks import list_session_task_candidates

REPOSITORY_BUSINESS_TOOLS = frozenset({
    "create_pr", "comment_pr", "close_pr", "get_pr_info", "list_pr_comments",
    "updateWorkTask",
})
TASK_BUSINESS_TOOLS = frozenset({"create_pr", "updateWorkTask"})


def binding_required() -> str:
    return tool_error("WORKSPACE_REQUIRED", "当前操作需要已绑定的工作任务及目标仓库。")


class WorkTaskBindingMiddleware(AgentMiddleware, MiddlewareProvider):
    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.is_main and context.profile.can_deliver

    @classmethod
    def build(cls, context: MiddlewareContext) -> WorkTaskBindingMiddleware:
        return cls(context.services.database)

    def __init__(self, database: Database | None = None) -> None:
        self._database = database

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        turn = getattr(request.runtime, "context", None)
        if not isinstance(turn, TurnContext):
            return await handler(request)
        lines = ["## 本轮任务与仓库"]
        # PromptContextMiddleware supplies the repository list for all coding roles.
        if not turn.opened_task:
            lines.append("本轮未打开任务。基础副本允许只读分析，修改代码需打开工作任务。")
        lines.append("按路径或 session_repo_id 定位仓库，系统按需准备目录。同一任务的仓库可并行访问。"
                     "refreshRepositoryMemory 无需任务。")
        if not turn.task_id and self._database is not None and turn.session.user_id is not None:
            async with self._database.session() as db:
                candidates = await list_session_task_candidates(db, session=turn.session)
            lines.append("本会话可核对的活跃任务（最多 10 条，候选不代表已绑定或已授权） "
                         + json.dumps(candidates, ensure_ascii=False))
        base = request.system_message
        text = "\n\n".join(filter(None, (base.text if base else "", "\n".join(lines))))
        return await handler(request.override(system_message=SystemMessage(content=text)))

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        name = str(request.tool_call.get("name") or "")
        if name not in REPOSITORY_BUSINESS_TOOLS:
            return await handler(request)
        turn = current_turn()
        if turn is None:
            turn = getattr(request.runtime, "context", None)
        turn = turn if isinstance(turn, TurnContext) else None
        if turn and turn.task_id and not turn.task_closed:
            return await handler(request)
        if name not in TASK_BUSINESS_TOOLS and turn and (turn.task or turn.binding_service):
            return await handler(request)
        return ToolMessage(content=binding_required(), name=name,
                           tool_call_id=request.tool_call.get("id") or "", status="error")
