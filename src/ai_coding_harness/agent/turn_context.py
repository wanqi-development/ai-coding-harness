"""Native LangChain context for one turn, rebuilt after an approval pause."""

from __future__ import annotations

from typing import TYPE_CHECKING

from langgraph.runtime import get_runtime

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.turn_state import TurnRequest, TurnState
from ai_coding_harness.backends.user_preferences import TurnPreferences

if TYPE_CHECKING:
    from ai_coding_harness.session.context import Session
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.session.workspace import Workspace


class TurnContext:
    """Opaque runtime resources, never recursively validated as tool arguments."""

    __slots__ = ("binding_failed", "guard", "preferences", "runtime", "session", "skills", "state")

    def __init__(self, session: Session, runtime: SandboxRuntime | Workspace, state: TurnState) -> None:
        self.guard = GuardState()
        self.preferences = TurnPreferences()
        self.skills = SkillSnapshot()
        self.binding_failed = False
        self.session = session
        self.runtime = runtime
        self.state = state  # Shared with configurable until legacy consumers are migrated.

    @property
    def request(self) -> TurnRequest:
        return self.state.intent_context

    def bind_workspace(self, session: Session, workspace: Workspace) -> None:
        """Update both scoped references between graph runs after a successful bind."""
        self.session = session
        self.runtime = workspace
        self.binding_failed = False

    @property
    def workspace(self) -> Workspace | None:
        from ai_coding_harness.session.workspace import Workspace

        return self.runtime if isinstance(self.runtime, Workspace) else None

    @property
    def task(self) -> TaskContext | None:
        workspace = self.workspace
        return workspace.task if workspace else None


def current_turn() -> TurnContext | None:
    """For tools without an injected ToolRuntime, including direct calls outside a graph."""
    try:
        runtime = get_runtime(TurnContext)
    except RuntimeError:
        return None
    context = getattr(runtime, "context", None)
    return context if isinstance(context, TurnContext) else None


def current_task() -> TaskContext | None:
    context = current_turn()
    return context.task if context else None
