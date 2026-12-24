"""Plan selection and execution permissions for a single logical turn."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class PlanState:
    plan_id: int | None = None
    confirmed_plan_id: int | None = None
    awaiting_confirmation_id: int | None = None
    _attempts: dict[tuple[int, str], int] = field(default_factory=dict)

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
            "plan_step_attempts": [[pid, step, n] for (pid, step), n in self._attempts.items()],
        }

    @classmethod
    def restore(cls, saved: dict[str, Any]) -> PlanState:
        return cls(
            plan_id=saved.get("plan_id"),
            confirmed_plan_id=saved.get("confirmed_plan_id"),
            awaiting_confirmation_id=saved.get("runtime_state", {}).get("awaiting_plan_confirmation_id"),
            _attempts={(pid, step): n for pid, step, n in saved.get("plan_step_attempts", ())},
        )
