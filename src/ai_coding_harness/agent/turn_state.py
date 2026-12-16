"""Shared turn request, accounting and business state."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ai_coding_harness.agent.guard_state import ABORT_REASON, LOOP_ABORT_MARKER, TurnStop

__all__ = [
    "ABORT_REASON", "LOOP_ABORT_MARKER", "TurnAccounting", "TurnRequest", "TurnState", "TurnStop",
]

if TYPE_CHECKING:
    from ai_coding_harness.observability.execution_audit import ExecutionRecorder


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


class TurnState:
    """单轮请求、交接、用量及执行审计。"""

    @property
    def message(self) -> str:
        return self.intent_context.message

    @message.setter
    def message(self, value: str) -> None:
        self.intent_context.message = value

    def __init__(
        self,
        *,
        message: str | None = None,
        intent_context: TurnRequest | None = None,
        max_handoffs: int = 1,
        accounting: TurnAccounting | None = None,
    ) -> None:
        self.accounting = accounting if accounting is not None else TurnAccounting()
        self.intent_context = intent_context if intent_context is not None else TurnRequest()
        if message is not None:
            self.message = message
        self.max_handoffs = max_handoffs
        self.expired_credential_names: dict[str, list[str]] = {}
        self._handoffs = 0
        self.handoff_approval: dict[str, Any] | None = None
        #: 能力交接内层那一轮把用量交回来。
        self.usage_sink: Callable[[Mapping[str, Any]], None] | None = None
        self.execution_audit: ExecutionRecorder | None = None

    def note_handoff(self) -> int | None:
        """记一次交接；本轮已经交过手了则返回 ``None``。"""
        if self._handoffs >= self.max_handoffs:
            return None
        self._handoffs += 1
        return self._handoffs
