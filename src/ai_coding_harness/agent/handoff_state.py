"""Single-turn handoff quota and nested graph interrupt replay."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class HandoffState:
    count: int = 0
    approval: dict[str, Any] | None = None
    usage_sink: Callable[[Mapping[str, Any]], None] | None = None

    def reserve(self, limit: int) -> int | None:
        if self.count >= limit or self.approval is not None:
            return None
        self.count += 1
        return self.count

    def pending_for(self, call_id: str | None) -> dict[str, Any] | None:
        if self.approval is not None and self.approval["tool_call_id"] == call_id:
            return self.approval
        return None

    def checkpoint(self) -> dict[str, Any]:
        return {"handoffs": self.count, "handoff_approval": self.approval}

    @classmethod
    def restore(cls, saved: Mapping[str, Any]) -> HandoffState:
        return cls(count=saved.get("handoffs", 0), approval=saved.get("handoff_approval"))
