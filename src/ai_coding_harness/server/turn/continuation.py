"""The persisted _turn payload shared by approval pause and resume."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from ai_coding_harness.agent.turn_state import PrReviewTarget, TurnAccounting, TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.core.delivery_policy import DeliveryPreference, DeliveryRequest
from ai_coding_harness.tools.delivery import DeliveryCandidate, DeliveryTurn, GitCandidate

from .collector import TurnStreamCollector
from .common import _redacted_parts

_RUNTIME_FIELDS = (
    "work_task_id",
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
    ) -> TurnContinuation:
        result = collector.snapshot()
        return cls(
            state={
                "history": list(state.history),
                "plan_id": state.plan_id,
                "confirmed_plan_id": state.confirmed_plan_id,
                "pr": state.pr,
                "work_task_payload": state.work_task_payload,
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
                "runtime_state": {name: getattr(state, name) for name in _RUNTIME_FIELDS},
                "review_targets": {
                    str(key): asdict(target) for key, target in state.review_targets.items()
                },
                "delivery": {
                    key: value
                    for key, value in asdict(state.delivery).items()
                    if key != "review_snapshot_dirs"
                }
                if state.delivery is not None
                else None,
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

    def restore_state(
        self,
        *,
        message: str,
        settings: Settings,
        allowed_intents: Sequence[str],
        rejudge: Callable[[str, Sequence[str]], Awaitable[Any]] | None = None,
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
        review_targets = saved.pop("review_targets", {})
        delivery = saved.pop("delivery", None)
        state = TurnState(
            message=message,
            repeats=settings.loop_guard_repeats,
            tool_call_limit=settings.turn_tool_call_limit,
            tool_call_warning=settings.turn_tool_call_warning,
            allowed_intents=allowed_intents,
            rejudge=rejudge,
            accounting=accounting,
            **saved,
        )
        state.tool_attempts = attempts
        state.tool_attempt_ids = attempt_ids
        state.repeat_call_ids = repeat_ids
        state.replaying_tool_attempts = attempt_ids.copy()
        state.replaying_repeat_calls = repeat_ids.copy()
        state.tool_budget_notified = budget_notified
        # Older continuations on SQLite can still contain NUL-delimited keys.
        state._counts = {
            json.dumps(key.split("\x00", 3)) if "\x00" in key else key: count
            for key, count in counts.items()
        }
        state._handoffs = handoffs
        state.handoff_approval = handoff_approval
        state.review_snapshot_dirs.update(snapshot_dirs)
        state.last_validation = last_validation
        for name, value in runtime_state.items():
            if hasattr(state, name):
                setattr(state, name, value)
        state.review_targets = {
            int(key): PrReviewTarget(**target) for key, target in review_targets.items()
        }
        if delivery is not None:
            state.delivery = _restore_delivery(delivery, state)
        return state


def _restore_delivery(saved: dict[str, Any], state: TurnState) -> DeliveryTurn:
    delivery = dict(saved)
    # Older graphs included these two dispatch markers.
    delivery.pop("review_todo_id", None)
    delivery.pop("review_started_id", None)
    candidate = delivery.pop("candidate")
    if candidate is not None:
        candidate = DeliveryCandidate(**{**candidate, "git": GitCandidate(**candidate["git"])})
    request = DeliveryRequest(**delivery.pop("request"))
    preferences = tuple(DeliveryPreference(**p) for p in delivery.pop("preferences"))
    return DeliveryTurn(
        **delivery,
        request=request,
        preferences=preferences,
        candidate=candidate,
        review_snapshot_dirs=state.review_snapshot_dirs,
    )
