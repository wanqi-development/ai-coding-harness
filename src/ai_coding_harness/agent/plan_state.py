"""Plan selection and execution permissions for a single logical turn."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(slots=True)
class PlanState:
    plan_id: int | None = None
    confirmed_plan_id: int | None = None
    awaiting_confirmation_id: int | None = None
    turn_started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    published: set[int] = field(default_factory=set)
    pending_versions: dict[int, str] = field(default_factory=dict)
    _attempts: dict[tuple[int, str], int] = field(default_factory=dict)

    def version_changed(self, plan) -> bool:
        known = self.pending_versions.get(plan.id)
        if known is None:
            return plan.updated_at > self.turn_started_at
        return known != plan.updated_at.astimezone(UTC).isoformat()

    def published_for_confirmation(self, plan_id: int) -> None:
        self.plan_id = self.awaiting_confirmation_id = plan_id
        self.published.add(plan_id)
        self.pending_versions.pop(plan_id, None)
        if self.confirmed_plan_id == plan_id:
            self.confirmed_plan_id = None

    def bind(self, plan_id: int, *, delivery_only: bool = False) -> None:
        self.plan_id = plan_id
        if delivery_only:
            self.confirmed_plan_id = None
        else:
            self.confirmed_plan_id = plan_id
            if self.awaiting_confirmation_id == plan_id:
                self.awaiting_confirmation_id = None

    def repaired(self, plan_id: int, reset: list[str]) -> None:
        self.plan_id = plan_id
        if self.awaiting_confirmation_id == plan_id:
            self.awaiting_confirmation_id = None
        for step_id in reset:
            self._attempts.pop((plan_id, step_id), None)

    def attempt_count(self, plan_id: int, step_id: str) -> int:
        return self._attempts.get((plan_id, step_id), 0)

    def record_attempt(self, plan_id: int, step_id: str, count: int) -> None:
        self._attempts[plan_id, step_id] = count

    def checkpoint(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "confirmed_plan_id": self.confirmed_plan_id,
            "plan_turn_started_at": self.turn_started_at.isoformat(),
            "published_plan_ids": sorted(self.published),
            "pending_plan_versions": list(self.pending_versions.items()),
            "plan_step_attempts": [[pid, step, n] for (pid, step), n in self._attempts.items()],
        }

    @classmethod
    def restore(cls, saved: dict[str, Any]) -> PlanState:
        return cls(
            plan_id=saved.get("plan_id"),
            confirmed_plan_id=saved.get("confirmed_plan_id"),
            awaiting_confirmation_id=saved.get("runtime_state", {}).get("awaiting_plan_confirmation_id"),
            turn_started_at=(datetime.fromisoformat(saved["plan_turn_started_at"])
                             if saved.get("plan_turn_started_at") else datetime.min.replace(tzinfo=UTC)),
            published=set(saved.get("published_plan_ids", ())),
            pending_versions=dict(saved.get("pending_plan_versions", ())),
            _attempts={(pid, step): n for pid, step, n in saved.get("plan_step_attempts", ())},
        )
