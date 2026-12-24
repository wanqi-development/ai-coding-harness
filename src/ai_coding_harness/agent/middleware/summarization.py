"""Project-specific context compaction."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import replace
from typing import Annotated, Any, NoReturn, NotRequired

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.summarization import (
    SummarizationMiddleware,
    SummarizationState,
)

try:  # deepagents >= 0.6.12 的长名字
    from deepagents.middleware.summarization import (
        DEEPAGENTS_DEFAULT_SUMMARY_PROMPT as _DEFAULT_SUMMARY_PROMPT,
    )
except ImportError:  # deepagents 0.6.11：conda 里实际装的是这个
    from deepagents.middleware.summarization import (
        DEFAULT_SUMMARY_PROMPT as _DEFAULT_SUMMARY_PROMPT,
    )
from langchain.agents.middleware import (
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.compaction_controller import (
    CompactionPolicy,
    ContextCompactionController,
)
from ai_coding_harness.agent.middleware.context_calibration import CalibratedTokenCounter
from ai_coding_harness.agent.reasoning_history import strip_reasoning_history
from ai_coding_harness.agent.tokens.compaction import (
    CompactionCounter,
    CompactionEstimateUnavailable,
    approved_routes,
    prepare_compaction_counter,
)
from ai_coding_harness.agent.tokens.recorder import logical_call, record_preflight
from ai_coding_harness.agent.turn_context import current_task, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.tools.context import get_configurable

logger = logging.getLogger(__name__)

COMPACTION_STATE_KEY = "_context_compaction"
PER_CALL_COMPACTION_AGENTS = frozenset({"coder", "planner", "reviewer"})


SUMMARY_MUST_KEEP = """\
## 必须保留（MUST KEEP）
你只看到被逐出的旧消息；最近一段消息会原样保留，不在你的输入里。
不要总结或复述最近消息；只保留理解它们所需的前情，以及旧消息里不可恢复的信息。

P0（优先保留；宁可少写背景，也不要丢这些）：
1. 用户显式约束/纠正：逐字引用关键短句（“不要做 X”“改成 Y”“路径是 Z”“必须先…”），
   不要改写成概括。只引用约束所在的短句，不要抄整段对话；
   若原话含 API key/token/密码/完整环境变量，必须打码，只写“已配置”。
2. 精确标识符：文件路径、函数/类签名、命令串、错误码、版本号、配置键值；原样保留，
   不要改写、缩写或“整理”。
3. 当前状态：目标/意图、plan_id、PR 编号/链接/分支/base/head/commit、合并状态、
   未完成步骤、todo 状态、下一步。
4. 决策与取舍：已确认的方案、被否决的选项及原因。

P1：
5. 进度与失败：已完成的步骤、测试/命令结果、失败原因、阻塞/风险/待确认。
6. 可恢复指针：被压缩的工具输出保留“工具名 + 目标 + tool_call_id（若有）”；
   完整原文会落盘到会话历史文件（摘要消息里会给出路径）。

P0 反向（MUST DROP，写了等于埋雷）：
- 不要保留任何“能力 / 形态 / 工具可用性”的结论（如“这轮没有 task”“只能只读”
  “工具清单里没有 X”）。它们逐轮都可能变，下一轮读摘要时会被当成现状；
  只保留这一轮实际做了什么、还差什么。

可以丢弃：完整文件内容、完整 diff、重复的工具输出、逐行日志、思考过程。
长度：800~1200 字；P0 条目可以超出，先删背景叙述。
"""


def _build_summary_prompt() -> str:
    """默认提示词 + 本项目必须保留清单；插在 ``<messages>`` 之前。"""
    marker = "<messages>"
    if marker in _DEFAULT_SUMMARY_PROMPT:
        return _DEFAULT_SUMMARY_PROMPT.replace(marker, f"{SUMMARY_MUST_KEEP}\n\n{marker}", 1)
    return f"{_DEFAULT_SUMMARY_PROMPT}\n\n{SUMMARY_MUST_KEEP}"


#: 传给 ``SummarizationMiddleware`` 的完整摘要提示词。
HARNESS_SUMMARY_PROMPT = _build_summary_prompt()


class HarnessSummarizationState(SummarizationState):
    """Compaction statistics and inherited summarization state."""

    _context_compaction: Annotated[NotRequired[dict[str, Any]], PrivateStateAttr]


class HarnessSummarizationMiddleware(SummarizationMiddleware):
    """Execute controller decisions at the next complete model boundary."""

    state_schema = HarnessSummarizationState

    def __init__(
        self,
        *args: Any,
        agent: str,
        window: int,
        policy: CompactionPolicy,
        active_routes: frozenset[str] = frozenset(),
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._agent = agent
        self._window = window
        self._controller = ContextCompactionController(policy)
        self._active_routes = active_routes

    def _audit(self, stage: str, **fields: Any) -> None:
        task = current_task()
        logger.info(
            "CONTEXT_COMPACTION %s %s",
            stage,
            json.dumps(
                {
                    "project_id": get_configurable("project_id"),
                    "session_id": get_configurable("session_id") or get_configurable("thread_id"),
                    "task_id": task.task_id if task else None,
                    "agent_name": self._agent,
                    "run_id": current_logical_run.get(),
                    **fields,
                },
                ensure_ascii=False,
                default=str,
            ),
            extra={"agent": self._agent},
        )

    def _input_limit(self, request: ModelRequest) -> int:
        policy = self._controller.policy
        configured_output = getattr(request.model, "max_tokens", None) or 0
        return max(
            0,
            self._window
            - max(policy.output_reserve, configured_output)
            - policy.safety_margin,
        )

    def _budget(self, request: ModelRequest) -> int:
        overhead = self._count_tokens([], request.system_message, request.tools)
        return max(0, self._input_limit(request) - overhead)

    def _candidate(
        self,
        messages: list[Any],
        previous_event: dict[str, Any] | None,
        *,
        budget: int,
        active: CompactionCounter | None = None,
    ) -> tuple[int, list[str]]:
        """Retain a quarter of this request's input budget, respecting complete tool batches."""
        # 同一个 Agent 可处理不同预算的请求。只修改本次切分用的副本，复用上游的工具批次保护。
        helper = copy(self._lc_helper)
        if active is not None:
            helper.token_counter = active.history
            helper._partial_token_counter = active.history
        helper.keep = ("tokens", max(1, budget // 4))
        cutoff = min(helper._determine_cutoff_index(messages), max(0, len(messages) - 1))
        if cutoff <= (1 if previous_event else 0) or isinstance(messages[cutoff], ToolMessage):
            return 0, []
        # The summary in position zero represents the already compacted prefix.
        offset = int(bool(previous_event))
        first, last = messages[offset], messages[cutoff - 1]
        start = self._compute_state_cutoff(previous_event, offset)
        refs = [first.id or f"message:{start}", last.id or f"message:{start + cutoff - offset - 1}"]
        return cutoff, refs

    def _snapshot(
        self,
        request: ModelRequest,
        messages: list[Any],
        previous_event: dict[str, Any] | None,
        *,
        active: CompactionCounter | None = None,
    ) -> dict[str, Any]:
        # 纯上下文的token数量
        if active is not None:
            history_tokens, overhead = active.counts(request, messages)
            budget = max(0, self._input_limit(request) - overhead)
        else:
            history_tokens = self._count_tokens(messages, None, None)
            budget = self._budget(request)
        cutoff, refs = self._candidate(messages, previous_event, budget=budget, active=active)
        candidate = messages[int(bool(previous_event)) : cutoff]
        return {
            "usage_ratio": history_tokens / max(1, budget),
            "budget": budget,
            "history_tokens": history_tokens,
            "candidate_ids": refs,
            "candidate_cutoff": cutoff,
            "candidate_tokens": (
                (active.history(candidate) if active is not None else self._count_tokens(candidate, None, None))
                if cutoff else 0
            ),
            **({"counter": "active", "profile_version": active.profile.version} if active is not None else {}),
        }

    @staticmethod
    def _batch_complete(messages: list[Any]) -> bool:
        results = set()
        for message in reversed(messages):
            if isinstance(message, ToolMessage):
                results.add(message.tool_call_id)
                continue
            if isinstance(message, AIMessage) and message.tool_calls:
                return {call["id"] for call in message.tool_calls} == results
            break
        return not results

    def _turn_start(self, state: dict[str, Any], run_id: str | None) -> bool:
        if self._agent != MAIN_AGENT or not run_id:
            return False
        if (state.get(COMPACTION_STATE_KEY) or {}).get("checked_run_id") == run_id:
            return False
        # 交接、审批恢复或旧检查点可能没有本轮标记，沿用本轮已记录的主模型调用数。
        turn = current_turn()
        return turn is None or turn.accounting.calls_by_role.get(MAIN_AGENT, (0, 0))[0] == 0

    def _pause(self, reason: str, snapshot: dict[str, Any]) -> NoReturn:
        self._audit("paused", reason=reason, usage_before=snapshot["usage_ratio"])
        raise TurnStop(
            "上下文空间不足，当前执行已暂停。会话检查点已保留。",
            {"reason": "context_compaction", "compaction_failure": reason},
        )

    async def _execute_compaction(
        self, request: ModelRequest, raw: list[Any], cutoff: int
    ) -> tuple[list[Any], dict[str, Any]]:
        previous = request.state.get("_summarization_event")
        to_summarize, tail = self._partition_messages(raw, cutoff)
        backend = self._get_backend(request.state, request.runtime)
        archived, failed_media = await self._aoffload_inline_media(backend, to_summarize)
        if failed_media:
            raise RuntimeError("Context compaction could not archive inline media")
        summary = await self._acreate_summary(archived)
        if not summary or summary == "Previous conversation was too long to summarize.":
            raise RuntimeError("Context compaction did not produce a usable summary")
        file_path = await self._aoffload_to_backend(backend, archived)
        if not file_path:
            raise RuntimeError("Context compaction could not archive conversation history")
        head = self._build_new_messages_with_path(summary, file_path)
        return [*head, *tail], {
            "cutoff_index": self._compute_state_cutoff(previous, cutoff),
            "summary_message": head[0],
            "file_path": file_path,
        }

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        state = request.state
        previous = state.get("_summarization_event")
        messages = self._get_effective_messages(request)
        run_id = current_logical_run.get()
        turn_start = self._turn_start(state, run_id)
        model_boundary = self._agent in PER_CALL_COMPACTION_AGENTS
        batch_complete = self._batch_complete(state.get("messages", []))
        active = prepare_compaction_counter(request.override(messages=messages), self._active_routes)
        try:
            snapshot = self._snapshot(request, messages, previous, active=active)
        except CompactionEstimateUnavailable:
            active = None
            snapshot = self._snapshot(request, messages, previous)
        decision = self._controller.decide(
            snapshot, turn_start=turn_start, batch_complete=batch_complete,
            model_boundary=model_boundary,
        )
        compact_cutoff = snapshot["candidate_cutoff"]
        if (turn_start or model_boundary) and decision["decision"] == "deferred":
            self._audit("decision", **decision)
        update: dict[str, Any] = {}
        policy = self._controller.policy
        emergency_threshold = (
            policy.emergency_threshold if policy.emergency_enabled and not model_boundary else None
        )
        response = None
        if decision["decision"] == "deferred":
            try:
                outbound = request.override(messages=messages)
                record_preflight(
                    snapshot, compacted=False, request=outbound, input_limit=self._input_limit(outbound),
                    emergency_threshold=emergency_threshold,
                )
                response = await handler(outbound)
            except ContextOverflowError:
                decision = self._controller.decide(
                    snapshot, turn_start=turn_start, batch_complete=batch_complete,
                    force_reason="provider_context_overflow",
                    model_boundary=model_boundary,
                )

        execution = None
        if decision["decision"] != "deferred":
            forced = decision["decision"] == "forced"
            self._audit("decision", **decision)
            if not batch_complete or not compact_cutoff:
                self._pause("no_safe_cutoff", snapshot)
            started = time.perf_counter()
            try:
                compacted, event = await self._execute_compaction(request, messages, compact_cutoff)
                before = snapshot
                try:
                    after = self._snapshot(request, compacted, event, active=active)
                except CompactionEstimateUnavailable:
                    active = None
                    overflow = decision["reason"] == "provider_context_overflow"
                    before = self._snapshot(request, messages, previous)
                    allowed = before["candidate_cutoff"]
                    legacy_decision = self._controller.decide(
                        before, turn_start=turn_start, batch_complete=batch_complete,
                        force_reason="provider_context_overflow" if overflow else None,
                        model_boundary=model_boundary,
                    )
                    snapshot = before
                    decision = legacy_decision
                    forced = decision["decision"] == "forced"
                    if (
                        decision["decision"] == "deferred" or compact_cutoff > allowed
                        or (not forced and compact_cutoff != allowed)
                    ):
                        raise CompactionEstimateUnavailable() from None
                    after = self._snapshot(request, compacted, event)
                saved = before["history_tokens"] - after["history_tokens"]
                min_saved = 1 if forced else max(1, self._controller.policy.min_reclaimable_tokens)
                if saved < min_saved or after["history_tokens"] > after["budget"]:
                    raise ContextOverflowError("Compaction did not reclaim enough context")
            except Exception:
                logger.warning("Context compaction failed for %s", self._agent, exc_info=True)
                self._audit("failed", decision="forced" if forced else "approved")
                if forced:
                    self._pause("compaction_failed", snapshot)
            else:
                messages = compacted
                update["_summarization_event"] = event
                snapshot = after
                execution = {
                    "decision": decision["decision"],
                    "trigger": decision["trigger"],
                    "usage_before": decision["usage_ratio"],
                    "usage_after": snapshot["usage_ratio"],
                    "actual_saved_tokens": saved,
                    "summary_path": event["file_path"],
                    "duration_seconds": round(time.perf_counter() - started, 3),
                }

        if response is None:
            try:
                outbound = request.override(messages=messages)
                record_preflight(
                    snapshot, compacted=execution is not None, request=outbound,
                    input_limit=self._input_limit(outbound),
                    emergency_threshold=emergency_threshold,
                )
                response = await handler(outbound)
            except ContextOverflowError:
                self._pause("provider_context_overflow", snapshot)
        self._record_usage(response, self._count_tokens(messages, request.system_message, request.tools))
        if execution is not None:
            self._audit("executed", **execution)
        if self._agent == MAIN_AGENT and run_id:
            snapshot["checked_run_id"] = run_id
        update[COMPACTION_STATE_KEY] = snapshot
        return self._with_state(response, update)

    @staticmethod
    def _with_state(
        response: ModelResponse | ExtendedModelResponse, update: dict[str, Any]
    ) -> ExtendedModelResponse:
        if isinstance(response, ExtendedModelResponse):
            command = response.command
            if command is not None:
                update = {**(command.update or {}), **update}
                return ExtendedModelResponse(
                    model_response=response.model_response, command=replace(command, update=update)
                )
            response = response.model_response
        return ExtendedModelResponse(model_response=response, command=Command(update=update))

    async def _acreate_summary(self, messages_to_summarize: list[Any]) -> str:
        """Do not let historical reasoning leak through the summary request."""
        cleaned = strip_reasoning_history(messages_to_summarize)
        with logical_call("summary"):
            return await super()._acreate_summary(
                cleaned if cleaned is not None else messages_to_summarize
            )

    def _record_usage(self, response: Any, estimated: int) -> None:
        """把「这份消息的估算 vs 供应商真值」交给校准器；没有用量就什么也不做。"""
        recorder = getattr(self.token_counter, "record", None)
        if callable(recorder):
            recorder(response, estimated)


def profile_window(model: Any) -> int | None:
    """读取模型的有效输入窗口，缺失时由调用方使用配置的兜底窗口。"""
    profile = getattr(model, "profile", None)
    if not isinstance(profile, dict):
        return None
    window = profile.get("max_input_tokens")
    return window if isinstance(window, int) and window > 0 else None


def build_summarization(
    model: BaseChatModel,
    backend: BackendProtocol,
    settings: Settings,
    *,
    agent: str = MAIN_AGENT,
    form: str | None = None,
) -> HarnessSummarizationMiddleware | None:
    """Build one independent compaction controller for each agent graph."""
    if not settings.context_summary_enabled:
        return None
    policies = json.loads(settings.context_compaction_policies)
    overrides = {
        **policies.get("default", {}),
        **policies.get(agent, {}),
        **(policies.get(form, {}) if form else {}),
    }
    # 已部署的策略可能仍带有旧门槛，其他未知配置继续由 CompactionPolicy 报错。
    for retired in ("redundancy_threshold", "min_new_tokens", "min_calls"):
        overrides.pop(retired, None)
    policy = CompactionPolicy(**overrides)
    return HarnessSummarizationMiddleware(
        model,
        backend=backend,
        trigger=None,
        summary_prompt=HARNESS_SUMMARY_PROMPT,
        token_counter=CalibratedTokenCounter(model, agent=agent),
        trim_tokens_to_summarize=settings.context_summary_input_tokens,
        agent=agent,
        window=profile_window(model) or settings.fallback_context_window,
        policy=policy,
        active_routes=approved_routes(settings.token_estimation_active_report)
        if settings.token_estimation_mode == "active" else frozenset(),
    )
