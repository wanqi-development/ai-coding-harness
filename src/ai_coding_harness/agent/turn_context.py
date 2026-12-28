"""Native LangChain context for one turn, rebuilt after an approval pause."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from langgraph.runtime import get_runtime

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.handoff_state import HandoffState
from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.agent.pr_state import PrState
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.target_scope import TargetScope
from ai_coding_harness.agent.todo_state import TodoBindings
from ai_coding_harness.backends.user_preferences import TurnPreferences

if TYPE_CHECKING:
    from ai_coding_harness.observability.execution_audit import ExecutionRecorder
    from ai_coding_harness.server.turn.binding_service import WorkspaceBindingService
    from ai_coding_harness.session.context import Session
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.session.workspace import Workspace


@dataclass(slots=True)
class TurnAccounting:
    """Usage accounting and live frame throttling for a single turn."""

    intent_usage: dict[str, int] = field(default_factory=dict)
    last_usage_frame: float | None = None
    calls_by_role: dict[str, tuple[int, int]] = field(default_factory=dict)
    counted_tool_calls: set[str] = field(default_factory=set)
    calls_logged: bool = False

    def count_model(self, role: str) -> None:
        models, tools = self.calls_by_role.get(role, (0, 0))
        self.calls_by_role[role] = (models + 1, tools)

    def count_tool(self, role: str, call_id: str, *, task_id: str = "") -> None:
        if call_id:
            key = f"{role}:{task_id}:{call_id}"
            if key in self.counted_tool_calls:
                return
            self.counted_tool_calls.add(key)
        models, tools = self.calls_by_role.get(role, (0, 0))
        self.calls_by_role[role] = (models, tools + 1)


@dataclass(slots=True)
class TurnRequest:
    previous_intent: str | None = None
    dialogue: list[dict[str, str]] = field(default_factory=list)
    message: str = ""
    failed_progress: str = ""  # Classifier hint only, excluded from handoff and approval snapshots.


class TurnEvents:
    """Transient notifications emitted after a successful tool transaction."""

    def __init__(self) -> None:
        self._pending: list[dict[str, object]] = []

    def plan_closed(self, plan_id: int) -> None:
        self._pending.append({"type": "plan_closed", "plan_id": plan_id})

    def drain(self) -> list[dict[str, object]]:
        pending, self._pending = self._pending, []
        return pending


class TurnContext:
    """Opaque runtime resources, never recursively validated as tool arguments."""

    __slots__ = (
        "accounting",
        "base_workspace",
        "binding_failed",
        "binding_lock",
        "binding_receipts",
        "binding_service",
        "binding_version",
        "events",
        "execution_audit",
        "expired_credential_names",
        "guard",
        "handoff",
        "memory_lock",
        "memory_status",
        "memory_warnings",
        "plan",
        "pr",
        "preferences",
        "request",
        "retry_scope",
        "runtime",
        "session",
        "skills",
        "target_scope",
        "todo_bindings",
    )

    def __init__(
        self, session: Session, runtime: SandboxRuntime | Workspace,
        request: TurnRequest, accounting: TurnAccounting | None = None,
    ) -> None:
        self.binding_service: WorkspaceBindingService | None = None
        from uuid import uuid4

        self.retry_scope = uuid4().hex
        self.binding_version = 2
        self.binding_lock = asyncio.Lock()
        self.memory_lock = asyncio.Lock()
        self.memory_status: dict[int, str] = {}
        self.memory_warnings: set[int] = set()
        self.binding_receipts: dict[str, tuple[str, str]] = {}
        self.base_workspace = (session, runtime)
        self.request = request
        self.accounting = accounting if accounting is not None else TurnAccounting()
        self.execution_audit: ExecutionRecorder | None = None
        self.expired_credential_names: dict[str, list[str]] = {}
        self.target_scope = TargetScope()
        self.todo_bindings = TodoBindings()
        self.guard = GuardState()
        self.handoff = HandoffState()
        self.events = TurnEvents()
        self.plan = PlanState()
        self.pr = PrState()
        self.preferences = TurnPreferences()
        self.skills = SkillSnapshot()
        self.binding_failed = False
        self.session = session
        self.runtime = runtime

    def bind_workspace(self, session: Session, workspace: Workspace) -> None:
        """Update both scoped references atomically after a successful bind."""
        self.session = session
        self.runtime = workspace
        self.binding_failed = False

    def restore_qa_view(self) -> None:
        """Discard the inner agent's workspace permissions after a QA handoff."""
        self.session, self.runtime = self.base_workspace
        self.plan = PlanState(turn_started_at=self.plan.turn_started_at, published=self.plan.published)
        self.pr = PrState()
        self.target_scope = TargetScope()
        self.binding_failed = False
        self.binding_receipts.clear()

    def redact_terms(self, settings: object) -> tuple[str, ...]:
        """Resolve secrets from the current workspace snapshot without retaining them."""
        from ai_coding_harness.safety.credential_pii import credential_terms

        return credential_terms(settings, getattr(self.session, "repo", None))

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


def current_plan() -> PlanState | None:
    context = current_turn()
    return context.plan if context else None


def current_pr() -> PrState | None:
    context = current_turn()
    return context.pr if context else None
