"""State for one invocation of the turn executor."""

from dataclasses import dataclass, field
from typing import Any

from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.db.dao.execution_runs import ExecutionStatus


@dataclass(slots=True)
class TurnExecution:
    context: TurnContext
    intent: str
    terms: tuple[str, ...]
    paused: bool = False
    status: ExecutionStatus = ExecutionStatus.COMPLETED
    detail: dict[str, Any] = field(default_factory=dict)

    def mark_paused(self) -> None:
        self.paused = True
        self.status = ExecutionStatus.PAUSED
