"""Shared middleware setup for tests that build a graph without a session manager."""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel

from ai_coding_harness.agent.middleware.assembly import MiddlewareContext, get_middleware
from ai_coding_harness.agent.profiles import AgentProfile, profile_for
from ai_coding_harness.config import Settings


def graph_middleware(
    role: str,
    model: BaseChatModel,
    *,
    intent: str = "coding",
    context: MiddlewareContext | None = None,
    profile: AgentProfile | None = None,
) -> list[AgentMiddleware]:
    context = context or MiddlewareContext(settings=Settings(_env_file=None))
    return get_middleware(profile or profile_for(intent), role=role, model=model, context=context)
