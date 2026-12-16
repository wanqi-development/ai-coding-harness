"""Shared turn request, accounting and business state."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ai_coding_harness.agent.guard_state import ABORT_REASON, LOOP_ABORT_MARKER, TurnStop

__all__ = [
    "ABORT_REASON", "LOOP_ABORT_MARKER", "PrReviewTarget", "TurnAccounting", "TurnRequest", "TurnState", "TurnStop",
]

if TYPE_CHECKING:
    from ai_coding_harness.observability.execution_audit import ExecutionRecorder


@dataclass(frozen=True)
class PrReviewTarget:
    pull_request_id: int
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    snapshot_dir: str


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
    """一轮的运行时状态：请求、交接、PR 与方案。

    每轮新建一个，经 ``configurable["turn_state"]`` 注入。工具可以写入本轮产生的事实：

    - ``create_pr`` 成功 / 复用时写 ``pr``；
    - ``updatePlanStatus`` 与 ``get_plan`` 写 ``plan_id``。

    这些字段只活一轮，用于后续中间件判断“本轮是否已经建 PR / 正在执行哪份方案”。
    """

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
        plan_id: int | None = None,
        confirmed_plan_id: int | None = None,
        pr: int | None = None,
        accounting: TurnAccounting | None = None,
    ) -> None:
        self.accounting = accounting if accounting is not None else TurnAccounting()
        self.intent_context = intent_context if intent_context is not None else TurnRequest()
        if message is not None:
            self.message = message
        self.user_preferences: str | None = None
        self.skill_snapshot = None
        self.max_handoffs = max_handoffs
        #: 本轮真实创建 / 复用的 PR 编号；没有就是 ``None``。
        self.pr: int | None = pr
        self.pr_refs: dict[str, str] | None = None
        #: 本轮正在处理的方案编号；由 plan 工具写入。
        self.plan_id: int | None = plan_id
        self.confirmed_plan_id = confirmed_plan_id
        self.closed_plan_ids: list[int] = []
        #: 当前 coder 调用内各方案步骤的尝试数，用于限制自动重试。
        self.plan_step_attempts: dict[tuple[int, str], int] = {}
        self.awaiting_plan_confirmation_id: int | None = None
        #: 最近一次持久化审查；由 ``save_review`` 写入。
        self.review_id: int | None = None
        self.review_payload: dict[str, Any] | None = None
        self.review_targets: dict[int, PrReviewTarget] = {}
        self.review_snapshot_dirs: set[str] = set()
        self.pr_review_lock = asyncio.Lock()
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
