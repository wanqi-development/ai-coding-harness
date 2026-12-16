"""The persisted _turn payload shared by approval pause and resume."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.handoff_state import HandoffState
from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.agent.pr_state import PrState
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.agent.turn_state import (
    TurnAccounting,
    TurnRequest,
)

from .collector import TurnStreamCollector
from .common import _redacted_parts


@dataclass(frozen=True, slots=True)
class TurnContinuation:
    """Serialize only JSON state; live backend, callbacks and locks are rebuilt."""

    state: dict[str, Any]
    pr_refs: dict[str, str] | None
    stream: dict[str, Any]
    audit_run_id: str | None = None

    @classmethod
    def from_details(cls, details: Mapping[str, Any]) -> TurnContinuation:
        return cls(
            state=dict(details.get("state") or {}),
            pr_refs=details.get("pr_refs"),
            audit_run_id=details.get("audit_run_id"),
            stream={
                name: details[name]
                for name in ("text", "parts", "run_events", "usage")
                if name in details
            },
        )

    @classmethod
    def capture(
        cls,
        context: TurnContext,
        collector: TurnStreamCollector,
        terms: tuple[str, ...],
    ) -> TurnContinuation:
        task = context.task
        plan, pr = context.plan, context.pr
        result = collector.snapshot()
        guard_fields = context.guard.checkpoint()
        validation_version = guard_fields.pop("validation_version")
        return cls(
            state={
                "intent_context": {
                    "previous_intent": context.request.previous_intent,
                    "dialogue": [dict(item) for item in context.request.dialogue],
                },
                **plan.checkpoint(),
                **pr.checkpoint(),
                "task_context": task.checkpoint() if task else None,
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
                    "work_target_binding_failed": context.binding_failed,
                    "validation_version": validation_version,
                    "skill_snapshot": context.skills.checkpoint(),
                },
            },
            pr_refs=pr.refs,
            audit_run_id=context.execution_audit.run_id if context.execution_audit is not None else None,
            stream={
                "text": result.text,
                "parts": _redacted_parts(result.parts, terms),
                "run_events": result.run_events,
                "usage": collector.run_log.usage_snapshot(),
            },
        )

    def to_details(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "pr_refs": self.pr_refs,
            **self.stream,
            **({"audit_run_id": self.audit_run_id} if self.audit_run_id is not None else {}),
        }

    @property
    def binding_failed(self) -> bool:
        return bool((self.state.get("runtime_state") or {}).get("work_target_binding_failed"))

    def workspace_checkpoint(self) -> dict[str, Any]:
        """Return untrusted identifiers, never an executable TaskContext."""
        if "task_context" in self.state:
            checkpoint = self.state["task_context"]
            if checkpoint is None:
                return {}
            if not isinstance(checkpoint, dict) or not {"session_id", "session_repo_id", "task_id"} <= checkpoint.keys():
                raise ValueError("审批缺少任务绑定信息。")
            return dict(checkpoint)
        # Older approvals split the binding between runtime_state and the tool response.
        runtime = self.state.get("runtime_state") or {}
        payload = self.state.get("work_task_payload") or {}
        if not isinstance(runtime, dict) or not isinstance(payload, dict):
            raise ValueError("审批任务信息无效。")
        result = {key: payload[key] for key in (
            "session_id", "session_repo_id", "task_id", "plan_id", "pull_request_id", "branch", "base_ref",
        ) if key in payload}
        for key, old in (("task_id", "work_task_id"), ("session_repo_id", "execution_session_repo_id"),
                         ("plan_id", "execution_plan_id"), ("pr_number", "execution_pr_number")):
            if runtime.get(old) is not None:
                if key in result and result[key] != runtime[old]:
                    raise ValueError("审批任务信息不一致。")
                result[key] = runtime[old]
        if result:
            result["operation"] = "deliver" if runtime.get("delivery_only") else "resume"
        return result

    def restore_skills(self) -> SkillSnapshot:
        return SkillSnapshot.restore(self.state.get("runtime_state", {}).get("skill_snapshot"))

    def restore_handoff(self) -> HandoffState:
        return HandoffState.restore(self.state)

    def restore_pr(self) -> PrState:
        return PrState.restore(self.state, self.pr_refs)

    def restore_plan(self) -> PlanState:
        return PlanState.restore(self.state)

    def restore_guard(self) -> GuardState:
        return GuardState.restore({
            **self.state,
            "validation_version": self.state.get("runtime_state", {}).get("validation_version", ""),
        })

    def restore_context(self, session, runtime, *, message: str) -> TurnContext:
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
        context.expired_credential_names = {
            key: list(names) for key, names in runtime_state.get("expired_credential_names", {}).items()
        }
        context.binding_failed = self.binding_failed
        context.guard = self.restore_guard()
        context.handoff = self.restore_handoff()
        context.plan = self.restore_plan()
        context.pr = self.restore_pr()
        context.skills = self.restore_skills()
        return context
