"""Validate Skill tool calls before they reach their handlers."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command
from pydantic import ValidationError

from ai_coding_harness.agent.middleware.base import MiddlewareProvider
from ai_coding_harness.tools.skill_args import SkillToolArgs


class SkillToolValidationMiddleware(AgentMiddleware, MiddlewareProvider):
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        schema = request.tool.args_schema if request.tool is not None else None
        if not isinstance(schema, type) or not issubclass(schema, SkillToolArgs):
            return await handler(request)

        call = request.tool_call
        args = dict(call["args"])
        for name, field in schema.model_fields.items():
            if InjectedToolCallId in field.metadata:
                args[name] = call["id"]
        try:
            schema.model_validate(args)
        except ValidationError as exc:
            fields = []
            for error in exc.errors(
                include_url=False, include_context=False, include_input=False
            )[:8]:
                location = error["loc"]
                field = location[0] if location and location[0] in schema.model_fields else None
                message = (
                    "移除工具参数定义中未声明的字段"
                    if error["type"] == "extra_forbidden" else error["msg"]
                )
                fields.append({"field": field, "message": message})
            return ToolMessage(
                content=json.dumps(
                    {"error": "Skill 工具参数校验失败，请修正参数后重试", "fields": fields},
                    ensure_ascii=False,
                ),
                name=call["name"],
                tool_call_id=call["id"],
                status="error",
            )
        return await handler(request)
