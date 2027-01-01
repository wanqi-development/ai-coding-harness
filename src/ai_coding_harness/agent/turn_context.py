"""Native LangChain context for one turn, rebuilt after an approval pause."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from langgraph.runtime import get_runtime

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.handoff_state import HandoffState
from ai_coding_harness.agent.memory_state import TurnMemory
from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.agent.pr_state import PrState
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.todo_state import TodoBindings
from ai_coding_harness.backends.user_preferences import TurnPreferences

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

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
        self.workspace_notice: Callable[[str], Awaitable[bool]] | None = None
        self._pending: list[dict[str, object]] = []

    def review_saved(self, payload: dict) -> None:
        self._pending.append({"type": "review", "review": payload})

    def plan_changed(self, plan_id: int, record_id: int | None = None) -> None:
        self._pending.append({
            "type": "plan_changed", "plan_id": plan_id, "change_id": uuid4().hex,
            **({"record_id": record_id} if record_id is not None else {}),
        })

    def memory_progress(self, progress: dict) -> None:
        self._pending.append({"type": "memory_progress", **progress})

    def memory_changed(self, repository_id: int) -> None:
        self._pending.append({"type": "memory_changed", "repository_id": repository_id, "change_id": uuid4().hex})

    def drain(self) -> list[dict[str, object]]:
        pending, self._pending = self._pending, []
        return pending


# ToolNode runs sibling calls concurrently. Only the current call sees its resource.
ResourceKey = tuple[int | None, int]


@dataclass(slots=True)
class _CallResource:
    turn: TurnContext
    key: ResourceKey
    pair: tuple[Session, Workspace]


_call_resource: ContextVar[_CallResource | None] = ContextVar("call_resource", default=None)


class TurnContext:
    """Opaque runtime resources, never recursively validated as tool arguments."""

    __slots__ = (
        "_pr",
        "_runtime",
        "_session",
        "accounting",
        "approval_tasks",
        "base_workspace",
        "binding_lock",
        "binding_receipts",
        "binding_service",
        "binding_version",
        "coder_sources",
        "events",
        "execution_audit",
        "expired_credential_names",
        "guard",
        "handoff",
        "memory_refresh",
        "opened_task",
        "plan",
        "preferences",
        "pull_locks",
        "pull_sync",
        "repository_pr",
        "request",
        "resource_locks",
        "resources",
        "resumed_source",
        "retry_scope",
        "skills",
        "task_closed",
        "task_id",
        "todo_bindings",
    )

    def __init__(
        self, session: Session, runtime: SandboxRuntime | Workspace,
        request: TurnRequest, accounting: TurnAccounting | None = None,
    ) -> None:
        self.binding_service: WorkspaceBindingService | None = None

        self.retry_scope = uuid4().hex
        self.binding_version = 2
        self.binding_lock = asyncio.Lock()
        self.memory_refresh = TurnMemory()
        self.pull_sync: dict[int, dict] = {}
        # Registered pull IDs for refreshes, (repository_id, number) for unregistered platform calls.
        self.pull_locks: dict[int | tuple[int, int], asyncio.Lock] = {}
        self.binding_receipts: dict[str, tuple[str, str]] = {}
        self.base_workspace = (session, runtime)
        self.request = request
        self.accounting = accounting if accounting is not None else TurnAccounting()
        self.execution_audit: ExecutionRecorder | None = None
        self.expired_credential_names: dict[str, list[str]] = {}
        self.coder_sources: dict[ResourceKey, int] = {}
        self.resumed_source: tuple[ResourceKey, str] | None = None
        self.resources: dict[ResourceKey, tuple[Session, Workspace]] = {}
        self.resource_locks: dict[ResourceKey, asyncio.Lock] = {}
        self.repository_pr: dict[int, PrState] = {}
        self.approval_tasks: dict[str, TaskContext] = {}
        self.opened_task: dict = {}
        self.task_closed = False
        self.task_id = getattr(getattr(runtime, "task", None), "task_id", None)
        self.todo_bindings = TodoBindings()
        self.guard = GuardState()
        self.handoff = HandoffState()
        self.events = TurnEvents()
        self.plan = PlanState()
        self._pr = PrState()
        self.preferences = TurnPreferences()
        self.skills = SkillSnapshot()
        self._session = session
        self._runtime = runtime

    @property
    def resource_key(self) -> ResourceKey | None:
        call = _call_resource.get()
        return call.key if call and call.turn is self else None

    @contextmanager
    def use_resource(self, key: ResourceKey):
        pair = self.resources.get(key)
        if pair is None:
            raise ValueError("仓库资源不可用。")
        token = _call_resource.set(_CallResource(self, key, pair))
        try:
            yield
        finally:
            _call_resource.reset(token)

    @property
    def session(self) -> Session:
        call = _call_resource.get()
        return call.pair[0] if call and call.turn is self else self._session

    @session.setter
    def session(self, session: Session) -> None:
        self._session = session

    @property
    def runtime(self) -> SandboxRuntime | Workspace:
        call = _call_resource.get()
        return call.pair[1] if call and call.turn is self else self._runtime

    @runtime.setter
    def runtime(self, runtime: SandboxRuntime | Workspace) -> None:
        self._runtime = runtime

    @property
    def pr(self) -> PrState:
        key = self.resource_key
        return self.repository_pr.setdefault(key[1], PrState()) if key else self._pr

    @pr.setter
    def pr(self, state: PrState) -> None:
        key = self.resource_key
        if key:
            self.repository_pr[key[1]] = state
        else:
            self._pr = state

    def bind_workspace(self, session: Session, workspace: Workspace) -> None:
        """Refresh the receipt of this call without changing any other call's resources."""
        task = workspace.task
        key = self.resource_key
        if key:
            if key != (task.task_id, task.session_repo_id):
                raise ValueError("回执仓库与调用目标不匹配。")
            call = _call_resource.get()
            previous = call.pair
            call.pair = session, workspace
            if self.resources.get(key) is previous:
                self.resources[key] = call.pair
        else:
            self._session, self._runtime = session, workspace
            self.task_id = task.task_id

    def approval_checkpoint(self, approval_id: str) -> dict | None:
        task = self.approval_tasks.get(approval_id)
        if task is None:
            # Inner graphs expose one pause at a time through the handoff tool.
            pending = self.handoff.approval or {}
            return pending.get("workspaces", {}).get(approval_id)
        checkpoint = task.checkpoint()
        if (task.task_id, task.session_repo_id) in self.resources or self.opened_task:
            binding = self.base_workspace[0].get_repository(task.session_repo_id)
            checkpoint["repository_id"] = binding.repository_id
        return checkpoint

    def restore_qa_view(self) -> None:
        """A handoff cannot change the logical turn's task identity."""
        self._session, self._runtime = self.base_workspace
        self.plan = PlanState(turn_started_at=self.plan.turn_started_at, published=self.plan.published,
                              pending_versions=self.plan.pending_versions)
        self._pr = PrState()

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


def directory_for_sandbox(sandbox: object) -> str | None:
    """The graph's shared backend may execute only in this call's resolved checkout."""
    call = _call_resource.get()
    if call is not None:
        _, workspace = call.pair
        if workspace.sandbox is sandbox:
            return workspace.task.repo_dir
    return None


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
