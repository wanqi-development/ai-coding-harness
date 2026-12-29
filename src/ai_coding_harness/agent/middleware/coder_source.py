"""Scope lazy PR source verification to a single Coder delegation."""

from langchain.agents.middleware import AgentMiddleware
from langgraph.runtime import Runtime

from ai_coding_harness.agent.coder_target import coder_sources
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.turn_context import TurnContext, current_turn


class CoderSourceMiddleware(AgentMiddleware, MiddlewareProvider):
    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.role == "coder"

    async def abefore_agent(self, state: dict, runtime: Runtime[TurnContext]) -> None:
        turn = runtime.context or current_turn()
        if isinstance(turn, TurnContext):
            coder_sources(turn).clear()
