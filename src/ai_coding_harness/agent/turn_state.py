"""一轮运行的公共状态与中止信号。

`TurnState` 不是某个中间件的私有配置：图、工具、主控、子智能体和 server 收尾都会读它。
因此它放在 agent 层，不放在 ``agent.middleware`` 里。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ai_coding_harness.config import DEFAULT_TURN_TOOL_CALL_LIMIT, DEFAULT_TURN_TOOL_CALL_WARNING

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

    from ai_coding_harness.observability.execution_audit import ExecutionRecorder
    from ai_coding_harness.session.task_context import TaskContext


#: 中止这一轮时写进记录正文的标记（与「〔已由用户终止〕」同一位置、同一口径）。
LOOP_ABORT_MARKER = "〔已中止：同一工具重复调用〕"

#: 中断记录 ``extra`` 里区分「哪条路中止的」。
ABORT_REASON = "repeated_tool"
TOOL_BUDGET_ABORT_REASON = "tool_budget"


@dataclass(frozen=True)
class PrReviewTarget:
    pull_request_id: int
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    snapshot_dir: str


def _call_key(args: Any) -> str:
    """把入参压成一个可比较的字符串。"""
    payload = dict(args) if isinstance(args, Mapping) else {"__args__": args}
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=repr)
    except (TypeError, ValueError):
        return repr(payload)


class TurnStop(Exception):
    """由运行守卫抛出，service 层收下并补一条中断记录。"""

    def __init__(self, marker: str, extra: Mapping[str, Any] | None = None) -> None:
        super().__init__(marker)
        self.marker = marker
        self.extra: dict[str, Any] = dict(extra or {})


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
    """一轮的运行时状态：请求、仓库快照、交接、PR、方案与中止标记。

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

    @property
    def work_task_id(self) -> int | None:
        return self.task_context.task_id if self.task_context else None

    @property
    def execution_session_repo_id(self) -> int | None:
        return self.task_context.session_repo_id if self.task_context else None

    @property
    def execution_plan_id(self) -> int | None:
        return self.task_context.plan_id if self.task_context else None

    @property
    def execution_pr_number(self) -> int | None:
        return self.task_context.pr_number if self.task_context else None

    @property
    def delivery_only(self) -> bool:
        return self.task_context is not None and self.task_context.delivery_only

    def __init__(
        self,
        *,
        message: str | None = None,
        task_context: TaskContext | None = None,
        intent_context: TurnRequest | None = None,
        repeats: int = 5,
        tool_call_limit: int = DEFAULT_TURN_TOOL_CALL_LIMIT,
        tool_call_warning: int = DEFAULT_TURN_TOOL_CALL_WARNING,
        max_handoffs: int = 1,
        plan_id: int | None = None,
        confirmed_plan_id: int | None = None,
        pr: int | None = None,
        work_task_payload: Mapping[str, Any] | None = None,
        accounting: TurnAccounting | None = None,
    ) -> None:
        self.accounting = accounting if accounting is not None else TurnAccounting()
        self.intent_context = intent_context if intent_context is not None else TurnRequest()
        if message is not None:
            self.message = message
        self.user_preferences: str | None = None
        self.repeats = repeats
        self.tool_call_limit = tool_call_limit
        self.tool_call_warning = (
            min(tool_call_warning, max(1, tool_call_limit - 1))
            if tool_call_limit and tool_call_warning else 0
        )
        self.tool_attempts = 0
        self.tool_budget_parent: TurnState | None = None
        self.tool_attempt_ids: set[str] = set()
        self.repeat_call_ids: set[str] = set()
        self.replaying_tool_attempts: set[str] = set()
        self.replaying_repeat_calls: set[str] = set()
        self.tool_budget_notified: set[str] = set()
        self.work_target_binding_failed = False
        self.validation_repo_dir = ""
        self.validation_backend: BackendProtocol | None = None
        self.validation_version = ""
        self.skill_snapshot = None
        self.last_validation: str | None = None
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
        #: 本轮绑定 / 新建的代码任务；coder 派发与创建 PR 都以它为准。
        self.task_context = task_context
        self.expired_credential_names: dict[str, list[str]] = {}
        # Display facts are not authorization to run a task.
        self.work_task_payload: dict[str, Any] | None = (
            dict(work_task_payload) if work_task_payload is not None else None
        )
        #: 重判意图的回调（``handoffTask`` 使用）。
        self._counts: dict[str, int] = {}
        self._handoffs = 0
        self.handoff_approval: dict[str, Any] | None = None
        #: 能力交接内层那一轮把用量交回来。
        self.usage_sink: Callable[[Mapping[str, Any]], None] | None = None
        #: 被守卫记下的中止。
        self.aborted: TurnStop | None = None
        self.execution_audit: ExecutionRecorder | None = None

    @property
    def enabled(self) -> bool:
        return self.repeats > 0

    def note_call(
        self, name: str, args: Any, agent: str = "", *, input_version: str = "",
    ) -> int:
        """记一次调用，返回它是本轮的第几次（1 起算）。"""
        # The key is stored in PostgreSQL JSONB when the turn pauses.
        key = json.dumps([agent, name, input_version, _call_key(args)])
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        return count

    def abort(self, name: str, count: int) -> TurnStop:
        """记下中止并返回异常对象，由守卫抛出。"""
        return self._stop(
            LOOP_ABORT_MARKER, {"aborted": ABORT_REASON, "tool": name, "repeats": count},
        )

    def abort_tool_budget(self, name: str) -> TurnStop:
        return self._stop(
            f"〔已中止：本轮工具请求超过 {self.tool_call_limit} 次〕",
            {
                "aborted": TOOL_BUDGET_ABORT_REASON,
                "tool": name,
                "tool_attempts": self.tool_attempts,
                "tool_limit": self.tool_call_limit,
            },
        )

    def _stop(self, marker: str, extra: dict[str, Any]) -> TurnStop:
        if self.aborted is None:
            if self.last_validation:
                marker += f"\n最后一次实际验证：{self.last_validation}"
                extra["last_validation"] = self.last_validation
            self.aborted = TurnStop(marker, extra)
        return self.aborted

    def note_handoff(self) -> int | None:
        """记一次交接；本轮已经交过手了则返回 ``None``。"""
        if self._handoffs >= self.max_handoffs:
            return None
        self._handoffs += 1
        return self._handoffs
