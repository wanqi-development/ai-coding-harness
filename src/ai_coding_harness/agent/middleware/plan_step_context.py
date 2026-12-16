"""Keep completed step details in storage and out of subsequent model calls."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import ToolMessage

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider


class PlanStepContextMiddleware(AgentMiddleware, MiddlewareProvider):
    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.role == "coder"

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        messages = list(request.messages)
        settled = {}
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, ToolMessage) or message.name not in (
                "get_plan", "recordPlanStep", "readPlanStep",
            ):
                continue
            if not isinstance(message.content, str):
                continue
            try:
                value = json.loads(message.content)
                key = (int(value["plan_id"]), str(value["step_id"]))
            except (KeyError, TypeError, ValueError):
                continue
            status = value.get("status")
            if message.name == "recordPlanStep" and status in ("done", "failed"):
                settled.setdefault(key, status)
            elif message.name in {"get_plan", "readPlanStep"} and key in settled:
                plan_id, step_id = key
                messages[index] = message.model_copy(update={
                    "content": f"方案 #{plan_id} 步骤 {step_id} 已记录为 {settled[key]}。"
                    "如需原文，用 get_plan 按步骤编号重读。",
                })
        return await handler(request.override(messages=messages) if settled else request)
