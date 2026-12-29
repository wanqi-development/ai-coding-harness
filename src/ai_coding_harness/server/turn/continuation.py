"""The persisted _turn payload shared by approval pause and resume."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.handoff_state import HandoffState
from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.agent.pr_state import PrState
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.todo_state import TodoBindings
from ai_coding_harness.agent.turn_context import (
    TurnAccounting,
    TurnContext,
    TurnRequest,
)

from .collector import TurnStreamCollector
from .common import _redacted_parts

if TYPE_CHECKING:
    from ai_coding_harness.session.context import Session
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
    from ai_coding_harness.session.workspace import Workspace


@dataclass(frozen=True, slots=True)
class TurnContinuation:
    """Serialize only JSON state; live backend, callbacks and locks are rebuilt."""

    state: dict[str, Any]
    pr_refs: dict[str, str] | None
    stream: dict[str, Any]

    @classmethod
    def from_details(cls, details: Mapping[str, Any]) -> TurnContinuation:
        return cls(
            state=dict(details.get("state") or {}),
            pr_refs=details.get("pr_refs"),
            stream={
                name: details[name]
                for name in ("text", "parts", "run_events", "usage", "todo_state")
                if name in details
            },
        )

    @classmethod
    def capture(
        cls,
        context: TurnContext,
        collector: TurnStreamCollector,
        terms: tuple[str, ...],
        *,
        approval_id: str | None = None,
    ) -> TurnContinuation:
        if approval_id is None:
            checkpoint = context.task.checkpoint() if context.task else None
        else:
            checkpoint = context.approval_checkpoint(approval_id)
        plan, pr = context.plan, context.pr
        result = collector.snapshot()
        guard_fields = context.guard.checkpoint()
        validation_version = guard_fields.pop("validation_version")
        return cls(
            state={
                "binding_version": context.binding_version,
                "graph_version": context.binding_version,
                "binding_mode": "direct",
                "retry_scope": context.retry_scope,
                "intent_context": {
                    "previous_intent": context.request.previous_intent,
                    "dialogue": [dict(item) for item in context.request.dialogue],
                },
                **plan.checkpoint(),
                **pr.checkpoint(),
                "task_context": checkpoint,
                "opened_task_id": context.task_id,
                "open_receipts": context.binding_receipts,
                "pull_sync": context.pull_sync,
                "repository_pr": {
                    str(key): {**state.checkpoint(), "refs": state.refs, "runtime_state": {
                        "review_id": state.review_id, "review_payload": state.review_payload,
                    }}
                    for key, state in context.repository_pr.items()
                },
                "intent_usage": dict(context.accounting.intent_usage),
                "calls_by_role": dict(context.accounting.calls_by_role),
                "counted_tool_calls": sorted(context.accounting.counted_tool_calls),
                **guard_fields,
                **context.handoff.checkpoint(),
                "runtime_state": {
                    "review_id": pr.review_id,
                    "review_payload": pr.review_payload,
                    "expired_credential_names": context.expired_credential_names,
                    "awaiting_plan_confirmation_id": plan.awaiting_confirmation_id,
                    "validation_version": validation_version,
                    "skill_snapshot": context.skills.checkpoint(),
                    "preference_reads": context.preferences.checkpoint(),
                    "todo_bindings": context.todo_bindings.checkpoint(),
                    "memory_refresh": context.memory_refresh.checkpoint(),
                    "manual_memory_target": context.memory_refresh.manual_target,
                },
            },
            pr_refs=pr.refs,
            stream={
                "text": result.text,
                "parts": _redacted_parts([
                    *({"kind": "progress_text", "content": item} for item in getattr(result, "progress", ())),
                    *result.parts,
                ], terms),
                "run_events": result.run_events,
                "usage": collector.run_log.usage_snapshot(),
                "todo_state": getattr(collector, "todo_checkpoint", dict)(),
            },
        )

    def to_details(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "pr_refs": self.pr_refs,
            **self.stream,
        }

    def _binding_version(self) -> int:
        version = self.state.get("binding_version", 2)
        if type(version) is not int or version != 2:
            raise ValueError("审批工作区版本不受支持，请重新发起请求。")
        if "graph_version" in self.state or "binding_mode" in self.state:
            mode = "direct"
            graph = self.state.get("graph_version")
            if type(graph) is not int or graph != version or self.state.get("binding_mode") != mode:
                raise ValueError("审批图版本与工作区绑定方式不匹配，请重新发起请求。")
        return version

    def workspace_checkpoint(self) -> dict[str, Any]:
        """Return untrusted identifiers, never an executable TaskContext."""
        version = self._binding_version()
        if version == 2 and "task_context" not in self.state:
            raise ValueError("审批缺少工作区快照，请重新发起请求。")
        if "task_context" in self.state:
            checkpoint = self.state["task_context"]
            if checkpoint is None:
                return {}
            if not isinstance(checkpoint, dict) or not {"session_id", "session_repo_id", "task_id"} <= checkpoint.keys():
                raise ValueError("审批缺少任务绑定信息。")
            if version == 2:
                required = {"operation", "plan_id", "pr_number", "pull_request_id", "branch", "base_ref"}
                if checkpoint.get("operation") == "repair":
                    required.update({"review_id", "submission_id", "reviewed_sha", "progress_sha"})
                if not required <= checkpoint.keys():
                    raise ValueError("审批工作区快照不完整，请重新发起请求。")
            return dict(checkpoint)
        return {}

    def repository_states(self, session: Session) -> dict[int, PrState]:
        states = {
            int(key): PrState.restore(value, value.get("refs"))
            for key, value in self.state.get("repository_pr", {}).items()
        }
        for key, state in states.items():
            repository_id = session.get_repository(key).repository_id
            if any(rid != repository_id for rid, _ in (
                state.review_targets.keys() | state.reports.keys() | state.deliveries.keys()
            )):
                raise ValueError("审查或交付仓库已变化。")
            if state.reports.keys() - state.review_targets.keys():
                raise ValueError("缺少对应审查快照。")
        return states

    def restore_context(
        self, session: Session, runtime: SandboxRuntime | Workspace, *, message: str,
    ) -> TurnContext:
        """Rebuild a turn using the validated workspace and fresh runtime resources."""
        saved = self.state
        accounting = TurnAccounting(
            intent_usage=dict(saved.get("intent_usage") or {}),
            calls_by_role={
                role: (models, tools)
                for role, (models, tools) in saved.get("calls_by_role", {}).items()
            },
            counted_tool_calls=set(saved.get("counted_tool_calls", ())),
        )
        runtime_state = saved.get("runtime_state", {})
        request = TurnRequest(**(saved.get("intent_context") or {}))
        request.message = message
        context = TurnContext(session, runtime, request, accounting)
        context.binding_version = self._binding_version()
        context.retry_scope = saved.get("retry_scope") or context.retry_scope
        context.expired_credential_names = {
            key: list(names) for key, names in runtime_state.get("expired_credential_names", {}).items()
        }
        opened_id = saved.get("opened_task_id")
        if opened_id is not None:
            if type(opened_id) is not int or opened_id <= 0 or context.task_id not in (None, opened_id):
                raise ValueError("审批对应任务编号不一致。")
            context.task_id = opened_id
        context.binding_receipts = dict(saved.get("open_receipts", {}))
        context.pull_sync = {int(rid): result for rid, result in saved.get("pull_sync", {}).items()}
        context.guard = GuardState.restore({
            **saved, "validation_version": runtime_state.get("validation_version", ""),
        })
        context.handoff = HandoffState.restore(saved)
        context.plan = PlanState.restore(saved)
        context.pr = PrState.restore(saved, self.pr_refs)
        context.repository_pr = self.repository_states(session)
        context.skills = SkillSnapshot.restore(runtime_state.get("skill_snapshot"))
        context.preferences.restore(runtime_state.get("preference_reads"))
        context.todo_bindings = TodoBindings.restore(runtime_state.get("todo_bindings"))
        manual_target = runtime_state.get("manual_memory_target")
        if runtime_state.get("memory_refresh") or manual_target is not None:
            repositories = {binding.repository_id for binding in session.repositories.values()}
            context.memory_refresh.restore(runtime_state.get("memory_refresh"), repositories)
            if type(manual_target) is int and manual_target in repositories:
                context.memory_refresh.manual_target = manual_target
        return context
