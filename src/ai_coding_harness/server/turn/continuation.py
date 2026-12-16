"""The persisted _turn payload shared by approval pause and resume."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.turn_state import (
    PrReviewTarget,
    TurnAccounting,
    TurnRequest,
    TurnState,
)
from ai_coding_harness.session.task_context import TaskContext

from .collector import TurnStreamCollector
from .common import _redacted_parts

_RUNTIME_FIELDS = (
    "expired_credential_names",
    "review_id",
    "review_payload",
)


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
        state: TurnState,
        collector: TurnStreamCollector,
        terms: tuple[str, ...],
        *, guard: GuardState, task: TaskContext | None = None, binding_failed: bool = False,
        skills: SkillSnapshot | None = None, plan: PlanState | None = None,
    ) -> TurnContinuation:
        plan = plan or PlanState()
        result = collector.snapshot()
        guard_fields = guard.checkpoint()
        validation_version = guard_fields.pop("validation_version")
        return cls(
            state={
                "intent_context": {
                    "previous_intent": state.intent_context.previous_intent,
                    "dialogue": [dict(item) for item in state.intent_context.dialogue],
                },
                **plan.checkpoint(),
                "pr": state.pr,
                "task_context": task.checkpoint() if task else None,
                "intent_usage": dict(state.accounting.intent_usage),
                "calls_by_role": dict(state.accounting.calls_by_role),
                "counted_tool_calls": sorted(state.accounting.counted_tool_calls),
                **guard_fields,
                "handoffs": state._handoffs,
                "handoff_approval": state.handoff_approval,
                "review_snapshot_dirs": sorted(state.review_snapshot_dirs),
                "runtime_state": {
                    **{name: getattr(state, name) for name in _RUNTIME_FIELDS},
                    "awaiting_plan_confirmation_id": plan.awaiting_confirmation_id,
                    "work_target_binding_failed": binding_failed,
                    "validation_version": validation_version,
                    "skill_snapshot": skills.checkpoint() if skills else None,
                },
                "review_targets": {
                    str(key): asdict(target) for key, target in state.review_targets.items()
                },
            },
            pr_refs=state.pr_refs,
            audit_run_id=state.execution_audit.run_id if state.execution_audit is not None else None,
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

    def restore_plan(self) -> PlanState:
        return PlanState.restore(self.state)

    def restore_guard(self) -> GuardState:
        return GuardState.restore({
            **self.state,
            "validation_version": self.state.get("runtime_state", {}).get("validation_version", ""),
        })

    def restore_state(self, *, message: str) -> TurnState:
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
        state = TurnState(
            message=message,
            accounting=accounting,
            intent_context=TurnRequest(**(saved.get("intent_context") or {})),
            pr=saved.get("pr"),
        )
        state._handoffs = saved.get("handoffs", 0)
        state.handoff_approval = saved.get("handoff_approval")
        state.review_snapshot_dirs.update(saved.get("review_snapshot_dirs", ()))
        for name in _RUNTIME_FIELDS:
            if name in runtime_state:
                setattr(state, name, runtime_state[name])
        state.review_targets = {
            int(key): PrReviewTarget(**target) for key, target in saved.get("review_targets", {}).items()
        }
        return state
