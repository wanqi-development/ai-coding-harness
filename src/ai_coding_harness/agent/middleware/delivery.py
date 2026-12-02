"""Dispatch the required post-coder review using the existing subagent tool."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage

from ai_coding_harness.core.stream import TASK_TOOL, TODO_TOOL
from ai_coding_harness.tools.context import get_configurable


class DeliveryReviewMiddleware(AgentMiddleware):
    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        state = get_configurable("turn_state")
        turn = getattr(state, "delivery", None)
        candidate = turn.candidate if turn is not None else None
        if (
            candidate is None or not candidate.needs_review
            or turn.review_started_id == candidate.submission_id
        ):
            return await handler(request)

        identifier = candidate.submission_id
        label = f"审查候选提交 {candidate.commit_sha[:12]}"
        if turn.review_todo_id != identifier:
            turn.review_todo_id = identifier
            todos = [
                {**item, "status": "pending"} if item["status"] == "in_progress" else dict(item)
                for item in request.state.get("todos", [])
                if item.get("content") != label
            ]
            todos.append({"content": label, "status": "in_progress"})
            name, args = TODO_TOOL, {"todos": todos}
        else:
            turn.review_started_id = identifier
            snapshot = (
                f"本轮 Git 快照在 {candidate.review_dir}，使用 git -C 读取该目录。"
                if candidate.review_dir else ""
            )
            name, args = TASK_TOOL, {
                "subagent_type": "reviewer",
                "description": (
                    f"只读审查任务 #{candidate.task_id} 候选提交 {candidate.commit_sha}。"
                    f"基准提交是 {candidate.git.base_sha}。"
                    f"{snapshot}"
                    "用两份固定 SHA 读取 diff，并用 git show <SHA>:<路径> 读取实际提交的源码。"
                    "对代码改动执行审查，以 stage=local 调用 save_review 保存结论；"
                    "报告摘要、未覆盖项和 review_id。"
                ),
            }
        message = AIMessage(content="", tool_calls=[
            {"name": name, "args": args, "id": f"delivery_{uuid4().hex}", "type": "tool_call"}
        ])
        return ModelResponse(result=[message])
