"""Keep historical reasoning out of every model request."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

from langchain.agents.middleware import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)

from ai_coding_harness.agent.reasoning_history import strip_reasoning_history


class ReasoningHistoryMiddleware(AgentMiddleware):
    """Keep reasoning out of model requests and newly checkpointed responses.

    Provider stream events are emitted before the response is saved to graph state.
    """

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        cleaned = strip_reasoning_history(request.messages)
        if cleaned is not None:
            request = request.override(messages=cleaned)
        response = await handler(request)
        extended = isinstance(response, ExtendedModelResponse)
        result = response.model_response if extended else response
        if not isinstance(result, ModelResponse):
            return response
        cleaned = strip_reasoning_history(result.result)
        if cleaned is None:
            return response
        sanitized = replace(result, result=cleaned)
        return replace(response, model_response=sanitized) if extended else sanitized
