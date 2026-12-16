"""Native LangChain context for one turn, rebuilt after an approval pause."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ai_coding_harness.agent.turn_state import TurnRequest, TurnState

if TYPE_CHECKING:
    from ai_coding_harness.session.context import Session
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
    from ai_coding_harness.session.workspace import Workspace


class TurnContext:
    """Opaque runtime resources, never recursively validated as tool arguments."""

    __slots__ = ("session", "runtime", "state")

    def __init__(self, session: Session, runtime: SandboxRuntime | Workspace, state: TurnState) -> None:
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
