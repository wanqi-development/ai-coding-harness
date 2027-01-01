"""Collect execution evidence directly at LangChain middleware boundaries."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from langchain.agents.middleware import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.middleware.logging import current_model_route, model_name
from ai_coding_harness.observability.execution_audit import current_recorder, parent_call
from ai_coding_harness.observability.run_log import usage_numbers
from ai_coding_harness.observability.tool_audit_policy import (
    PREFERENCE_TOOLS,
    tool_evidence,
    tool_failure_evidence,
)
from ai_coding_harness.safety.redact import redact


def error_detail(exc: BaseException, terms: tuple[str, ...]) -> dict[str, Any]:
    data = {"error_type": type(exc).__name__, "message": redact(str(exc), terms)[:800]}
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        data["status_code"] = code
    return data


def _tool_error_detail(name: str, exc: BaseException, terms: tuple[str, ...]) -> dict[str, Any]:
    if name in PREFERENCE_TOOLS:
        return {"error_type": type(exc).__name__}
    return error_detail(exc, terms)


def _error_status(exc: BaseException) -> str:
    if isinstance(exc, GraphInterrupt):
        return "paused"
    if isinstance(exc, TurnStop):
        return "blocked"
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    return "error"


class ExecutionAuditMiddleware(AgentMiddleware, MiddlewareProvider):
    """Record tool attempts outside the guards and link delegated graph activity."""

    @classmethod
    def build(cls, context: MiddlewareContext) -> ExecutionAuditMiddleware:
        return cls(actor=context.role)

    def __init__(self, actor: str) -> None:
        self.actor = actor

    async def abefore_agent(self, state: dict, runtime: Runtime[Any]) -> None:
        if audit := current_recorder():
            await audit.start_record(actor=self.actor, name=self.actor, kind="agent", call_id=str(uuid4()), status="started")

    async def aafter_agent(self, state: dict, runtime: Runtime[Any]) -> None:
        if audit := current_recorder():
            await audit.start_record(actor=self.actor, name=self.actor, kind="agent", call_id=str(uuid4()), status="completed")

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        audit = current_recorder()
        if audit is None:
            return await handler(request)
        name = request.tool_call["name"]
        args = request.tool_call.get("args")
        call_id = request.tool_call.get("id")
        input_detail, full_input = tool_failure_evidence(name, args, audit.terms)
        event_id = await audit.start_record(
            actor=self.actor,
            name=name,
            call_id=call_id,
            kind="tool",
            status="running",
            detail=input_detail,
            full=full_input,
        )
        token = parent_call.set(call_id) if name == "task" and call_id else None
        started = time.monotonic()
        try:
            result = await handler(request)
        except (Exception, asyncio.CancelledError) as exc:
            await audit.finish_record(
                event_id,
                status=_error_status(exc),
                duration_ms=round((time.monotonic() - started) * 1000),
                detail={
                    **input_detail,
                    **_tool_error_detail(name, exc, audit.terms),
                    **(exc.extra if isinstance(exc, TurnStop) else {}),
                },
                full=None,
            )
            raise
        finally:
            if token is not None:
                parent_call.reset(token)
        try:
            status, detail, full = tool_evidence(name, args, result, audit.terms, call_id=call_id)
        except Exception as exc:  # noqa: BLE001 - audit extraction must not mask the tool result
            status, detail, full = (
                "unavailable",
                {**input_detail, **_tool_error_detail(name, exc, audit.terms)},
                None,
            )
        turn = getattr(request.runtime, "context", None)
        task = getattr(turn, "task", None)
        if task is not None:
            detail = {**detail, "workspace": {
                "project_id": getattr(getattr(turn.session, "repo", None), "full_name", None),
                "session_repo_id": task.session_repo_id, "task_id": task.task_id, "plan_id": task.plan_id,
            }}
        await audit.finish_record(
            event_id,
            status=status,
            detail=detail,
            full=full,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        return result


class ExecutionModelAuditMiddleware(AgentMiddleware, MiddlewareProvider):
    """Record each model route selected by the fallback middleware."""

    @classmethod
    def build(cls, context: MiddlewareContext) -> ExecutionModelAuditMiddleware:
        return cls(actor=context.role)

    def __init__(self, actor: str) -> None:
        self.actor = actor

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        audit = current_recorder()
        if audit is None:
            return await handler(request)
        started = time.monotonic()
        name = model_name(request.model)
        call_id = str(uuid4())
        detail = {
            "route": current_model_route(),
            "messages": len(request.messages),
            "tools_available": len(request.tools),
            "recent_message_types": [message.type for message in request.messages[-4:]],
        }
        event_id = await audit.start_record(
            actor=self.actor, kind="model", call_id=call_id, name=name, status="running",
            detail=detail,
        )
        try:
            response = await handler(request)
        except (Exception, asyncio.CancelledError) as exc:
            duration_ms = round((time.monotonic() - started) * 1000)
            detail.update(error_detail(exc, audit.terms))
            await audit.finish_record(event_id, status=_error_status(exc), detail=detail, duration_ms=duration_ms)
            raise
        observed = (
            response.model_response if isinstance(response, ExtendedModelResponse) else response
        )
        result = next(
            (item for item in reversed(observed.result) if isinstance(item, AIMessage)), None
        )
        if result is not None:
            usage = usage_numbers(result.usage_metadata)
            detail.update(
                input_tokens=usage[0] if usage else None,
                output_tokens=usage[1] if usage else None,
                tool_calls=[
                    {"name": call["name"], "id": call.get("id")} for call in result.tool_calls
                ],
                finish_reason=result.response_metadata.get("finish_reason")
                or result.response_metadata.get("stop_reason"),
            )
        duration_ms = round((time.monotonic() - started) * 1000)
        await audit.finish_record(event_id, status="success", detail=detail, duration_ms=duration_ms)
        return response
