"""Expose repository business capabilities and guide missing target binding."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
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
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.work_tasks import list_session_task_candidates

REPOSITORY_BUSINESS_TOOLS = frozenset({
    "create_pr", "comment_pr", "close_pr", "get_pr_info", "list_pr_comments",
    "updateWorkTask",
})
TASK_BUSINESS_TOOLS = frozenset({"create_pr", "updateWorkTask"})


def binding_required(arguments: Mapping[str, Any], turn: TurnContext | None = None) -> str:
    """Return hints only. The binding flow independently verifies all identifiers."""
    turn = turn if turn is not None else current_turn()
    target = turn.target_scope.model_dump(exclude_none=True, exclude={"failure"}) if turn else {}
    if not target and isinstance(arguments.get("task_id"), int) and arguments["task_id"] > 0:
        target = {"task_id": arguments["task_id"]}
    return json.dumps({
        "error": "WORKSPACE_REQUIRED", "message": "当前操作需要先绑定工作任务及目标仓库。",
        "next_tool": "openWorkTask", "target": target,
        "guidance": "核对用户授权和目标后单独调用 openWorkTask，成功后重试原操作。"
        "已打开任务请用 prepareTaskRepository 核验，明确获准实施时用 startTaskWork。只读查询可用 inspectRepository。"
        "目标不明确时先查询方案或仓库并向用户澄清，禁止猜测编号或默认新建任务。",
    }, ensure_ascii=False)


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
        task = turn.task
        bound = task is not None and task.session_repo_id is not None and not turn.binding_failed
        lines = ["## 当前工作区绑定状态"]
        if bound:
            workspace = turn.workspace
            lines.append(json.dumps({
                **task.checkpoint(),
                "worktree": task.repo_dir,
                "repository": (getattr(turn.session, "repo", None).full_name
                               if getattr(turn.session, "repo", None) else None),
                "workspace_details": workspace.details if workspace else None,
                "pr_state": turn.pr.checkpoint(),
            }, ensure_ascii=False))
            if task.task_id is None:
                lines.append("当前仅绑定仓库，创建 PR、登记提交和更新任务前仍须用 openWorkTask 绑定代码任务。")
        else:
            lines.append("本轮尚未成功绑定目标工作区。PR 与任务业务工具已展示，调用前须先单独调用 openWorkTask。"
                         "仓库文件和命令需要先准备对应目录。禁止在尝试绑定前认定平台缺少这些能力。"
                         "纯问答、诊断结果解释可直接回答。")
        lines.append("用户明确要求刷新仓库记忆时，直接按会话仓库编号调用 refreshRepositoryMemory。"
                     "此操作无需绑定任务或工作区，目标不明确时先询问用户。")
        if turn.binding_failed:
            lines.append("上次绑定失败，必须核对原目标后重试，禁止切换目标或降级新建普通任务。")
        if turn.target_scope.model_dump(exclude_none=True):
            lines.append("本轮目标约束 " + turn.target_scope.model_dump_json(exclude_none=True))
        if not bound and self._database is not None and turn.session.user_id is not None:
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
        if (name == "updateWorkTask" and turn and not turn.binding_failed
                and turn.target_scope.task_id and not turn.target_scope.failure):
            return await handler(request)
        task = turn.task if turn else None
        if (task is None or task.session_repo_id is None
                or (turn is not None and turn.binding_failed)
                or (name in TASK_BUSINESS_TOOLS and task.task_id is None)):
            arguments = request.tool_call.get("args")
            return ToolMessage(
                content=binding_required(arguments if isinstance(arguments, Mapping) else {}, turn),
                name=name, tool_call_id=request.tool_call.get("id") or "", status="error",
            )
        return await handler(request)
