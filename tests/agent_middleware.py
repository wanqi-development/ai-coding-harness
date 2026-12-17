"""Shared middleware setup for tests that build a graph without a session manager."""

from collections.abc import Callable

from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel

from ai_coding_harness.agent.middleware.assembly import get_middleware
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareServices
from ai_coding_harness.agent.profiles import AgentProfile, profile_for
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from tests.session_factory import single_repo_session


def middleware_context(
    role: str,
    model: BaseChatModel,
    *,
    intent: str = "coding",
    profile: AgentProfile | None = None,
    settings: Settings | None = None,
    backend: BackendProtocol | None = None,
    fallback_model_for: Callable[[str, int | None], BaseChatModel | None] = lambda role, user_id: None,
) -> MiddlewareContext:
    session = single_repo_session("s", 1, RepoSpec(platform=Platform.GITHUB, owner="o", repo="r"), user_id=7)
    task = TaskContext(session_id=session.db_id, session_repo_id=1, repo_dir="/project/worktree")
    return MiddlewareContext(
        settings=settings or Settings(_env_file=None),
        session=session,
        runtime=Workspace(None, backend, task),
        profile=profile or profile_for(intent),
        role=role,
        model=model,
        services=MiddlewareServices(None, CommandSafety(), None, fallback_model_for),
    )


def graph_middleware(
    role: str,
    model: BaseChatModel,
    **kwargs,
) -> list[AgentMiddleware]:
    return get_middleware(middleware_context(role, model, **kwargs))
