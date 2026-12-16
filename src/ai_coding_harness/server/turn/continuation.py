"""The persisted _turn payload shared by approval pause and resume."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from ai_coding_harness.agent.turn_state import (
    PrReviewTarget,
    TurnAccounting,
    TurnRequest,
    TurnState,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.session.task_context import TaskContext

from .collector import TurnStreamCollector
from .common import _redacted_parts

_RUNTIME_FIELDS = (
    "expired_credential_names",
    "review_id",
    "review_payload",
    "awaiting_plan_confirmation_id",
    "validation_version",
    "skill_snapshot",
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
        *, task: TaskContext | None = None, binding_failed: bool = False,
    ) -> TurnContinuation:
        result = collector.snapshot()
        return cls(
            state={
                "intent_context": {
                    "previous_intent": state.intent_context.previous_intent,
                    "dialogue": [dict(item) for item in state.intent_context.dialogue],
                },
                "plan_id": state.plan_id,
                "confirmed_plan_id": state.confirmed_plan_id,
                "pr": state.pr,
                "task_context": task.checkpoint() if task else None,
                "intent_usage": dict(state.accounting.intent_usage),
                "calls_by_role": dict(state.accounting.calls_by_role),
                "counted_tool_calls": sorted(state.accounting.counted_tool_calls),
                "tool_attempts": state.tool_attempts,
                "tool_attempt_ids": sorted(state.tool_attempt_ids),
                "repeat_call_ids": sorted(state.repeat_call_ids),
                "tool_budget_notified": sorted(state.tool_budget_notified),
                "counts": dict(state._counts),
                "handoffs": state._handoffs,
                "handoff_approval": state.handoff_approval,
                "review_snapshot_dirs": sorted(state.review_snapshot_dirs),
                "last_validation": state.last_validation,
                "runtime_state": {
                    **{name: getattr(state, name) for name in _RUNTIME_FIELDS},
                    "work_target_binding_failed": binding_failed,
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

    def restore_state(
        self,
        *,
        message: str,
        settings: Settings,
    ) -> TurnState:
        saved = dict(self.state)
        saved.pop("open_prs", None)
        saved.pop("pr_state_known", None)
        accounting = TurnAccounting(
            intent_usage=dict(saved.pop("intent_usage", {}) or {}),
            calls_by_role={
                role: (models, tools)
                for role, (models, tools) in saved.pop("calls_by_role", {}).items()
            },
            counted_tool_calls=set(saved.pop("counted_tool_calls", ())),
        )
        attempts = saved.pop("tool_attempts", 0)
        attempt_ids = set(saved.pop("tool_attempt_ids", []))
        repeat_ids = set(saved.pop("repeat_call_ids", []))
        budget_notified = set(saved.pop("tool_budget_notified", []))
        counts = saved.pop("counts", {})
        handoffs = saved.pop("handoffs", 0)
        handoff_approval = saved.pop("handoff_approval", None)
        snapshot_dirs = saved.pop("review_snapshot_dirs", [])
        last_validation = saved.pop("last_validation", None)
        runtime_state = saved.pop("runtime_state", {})
        saved.pop("task_context", None)
        saved.pop("work_task_payload", None)
        review_targets = saved.pop("review_targets", {})
        saved.pop("delivery", None)
        saved.pop("history", None)
        context = TurnRequest(**(saved.pop("intent_context", None) or {}))
        state = TurnState(
            message=message,
            repeats=settings.loop_guard_repeats,
            tool_call_limit=settings.turn_tool_call_limit,
            tool_call_warning=settings.turn_tool_call_warning,
            accounting=accounting,
            intent_context=context,
            **saved,
        )
        state.tool_attempts = attempts
        state.tool_attempt_ids = attempt_ids
        state.repeat_call_ids = repeat_ids
        state.replaying_tool_attempts = attempt_ids.copy()
        state.replaying_repeat_calls = repeat_ids.copy()
        state.tool_budget_notified = budget_notified
        # Older continuations can still contain NUL-delimited keys.
        state._counts = {
            json.dumps(key.split("\x00", 3)) if "\x00" in key else key: count
            for key, count in counts.items()
        }
        state._handoffs = handoffs
        state.handoff_approval = handoff_approval
        state.review_snapshot_dirs.update(snapshot_dirs)
        state.last_validation = last_validation
        for name in _RUNTIME_FIELDS:
            if name in runtime_state:
                setattr(state, name, runtime_state[name])
        state.review_targets = {
            int(key): PrReviewTarget(**target) for key, target in review_targets.items()
        }
        return state
