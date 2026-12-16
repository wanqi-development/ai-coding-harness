"""Request and usage data for a single turn."""

from __future__ import annotations

from dataclasses import dataclass, field

from ai_coding_harness.agent.guard_state import ABORT_REASON, LOOP_ABORT_MARKER, TurnStop

__all__ = [
    "ABORT_REASON", "LOOP_ABORT_MARKER", "TurnAccounting", "TurnRequest", "TurnStop",
]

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
