"""Keep provider reasoning isolated while preserving DeepSeek history."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

from langchain.agents.middleware import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)

from ai_coding_harness.agent.middleware.base import MiddlewareProvider
from ai_coding_harness.agent.reasoning_history import strip_reasoning_history


class ReasoningHistoryMiddleware(AgentMiddleware, MiddlewareProvider):
    """Strip unrelated reasoning but retain tagged DeepSeek output for later turns.

    Provider stream events are emitted before the response is saved to graph state.
    """

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        cleaned = strip_reasoning_history(
            request.messages, keep_deepseek=getattr(request.model, "replay_deepseek_reasoning", False),
        )
        if cleaned is not None:
            request = request.override(messages=cleaned)
        response = await handler(request)
        extended = isinstance(response, ExtendedModelResponse)
        result = response.model_response if extended else response
        if not isinstance(result, ModelResponse):
            return response
        # Tagging occurs on the actual adapter, including after model fallback.
        cleaned = strip_reasoning_history(result.result, keep_deepseek=True)
        if cleaned is None:
            return response
        sanitized = replace(result, result=cleaned)
        return replace(response, model_response=sanitized) if extended else sanitized
