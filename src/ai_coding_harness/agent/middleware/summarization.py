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

from ai_coding_harness.agent.compaction_prompts import role_summary_prompt
from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.compaction_boundary import completed_step_boundaries
from ai_coding_harness.agent.middleware.compaction_controller import (
    CompactionPolicy,
    ContextCompactionController,
)
from ai_coding_harness.agent.middleware.context_calibration import CalibratedTokenCounter
from ai_coding_harness.agent.middleware.summary_context import load_summary_inputs
from ai_coding_harness.agent.middleware.summary_input import (
    WorkingContextSummarizer,
    sanitize,
    summary_inputs,
)
from ai_coding_harness.agent.tokens.compaction import (
    CompactionCounter,
    CompactionEstimateUnavailable,
    approved_routes,
    prepare_compaction_counter,
)
from ai_coding_harness.agent.tokens.recorder import record_preflight
from ai_coding_harness.agent.turn_context import TurnContext, current_task, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.tools.context import get_configurable

logger = logging.getLogger(__name__)

COMPACTION_STATE_KEY = "_context_compaction"
PER_CALL_COMPACTION_AGENTS = frozenset({"coder", "planner", "reviewer"})


HARNESS_SUMMARY_PROMPT = role_summary_prompt(MAIN_AGENT)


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
        database: Any = None,
        session: Any = None,
        summary_output_tokens: int = 8_192,
        summary_concurrency: int = 2,
        dynamic_backend: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._agent = agent
        self._window = window
        self._controller = ContextCompactionController(policy)
        self._active_routes = active_routes
        self._database = database
        self._session = session
        self._summary_output_tokens = summary_output_tokens
        self._summary_concurrency = summary_concurrency
        self._dynamic_backend = dynamic_backend

    def _get_backend(self, state: Any, runtime: Any):
        turn = getattr(runtime, "context", None)
        if not isinstance(turn, TurnContext):
            turn = current_turn()
        if self._dynamic_backend and isinstance(turn, TurnContext):
            return turn.runtime.backend
        return super()._get_backend(state, runtime)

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
        """Prefer a completed Coder step, otherwise retain a quarter of the history budget."""
        # 同一个 Agent 可处理不同预算的请求。只修改本次切分用的副本，复用上游的工具批次保护。
        helper = copy(self._lc_helper)
        if active is not None:
            helper.token_counter = active.history
            helper._partial_token_counter = active.history
        helper.keep = ("tokens", max(1, budget // 4))
        cutoff = min(helper._determine_cutoff_index(messages), max(0, len(messages) - 1))
        offset = int(bool(previous_event))
        if self._agent == "coder":
            count = active.history if active is not None else self.token_counter
            for boundary in reversed(completed_step_boundaries(messages)):
                if boundary <= offset:
                    continue
                candidate = count(messages[offset:boundary])
                policy = self._controller.policy
                # Old boundaries with no useful savings or an oversized remaining step fall back.
                if (
                    candidate - policy.summary_tokens >= policy.min_reclaimable_tokens
                    and count(messages[boundary:]) + policy.summary_tokens < budget
                ):
                    cutoff = boundary
                    break
        # A completed final step can be represented entirely by its Working Context.
        if cutoff <= offset or (cutoff < len(messages) and isinstance(messages[cutoff], ToolMessage)):
            return 0, []
        # The summary in position zero represents the already compacted prefix.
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
        inputs = await load_summary_inputs(
            request, agent=self._agent, database=self._database, session=self._session,
        )
        with summary_inputs(inputs):
            summary = await self._acreate_summary(archived)
        if not summary or summary == "Previous conversation was too long to summarize.":
            raise RuntimeError("Context compaction did not produce a usable summary")
        file_path = await self._aoffload_to_backend(backend, archived)
        if not file_path:
            raise RuntimeError("Context compaction could not archive conversation history")
        original = sanitize(inputs.original_task)
        working_context = (
            "## Original Task（系统独立保留的原始任务）\n"
            + original + "\n\n" + summary
        ) if original else summary
        head = self._build_new_messages_with_path(working_context, file_path)
        return [*head, *tail], {
            "cutoff_index": self._compute_state_cutoff(previous, cutoff),
            "summary_message": head[0],
            "file_path": file_path,
            "original_task": original,
            "working_context": summary,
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
        """Process every source fragment without requiring a trailing Human message."""
        policy = self._controller.policy
        # summary_tokens remains a savings estimate, independently of the generation cap.
        output_tokens = self._summary_output_tokens
        limit = min(
            self._lc_helper.trim_tokens_to_summarize or self._window,
            self._window - max(policy.output_reserve, output_tokens) - policy.safety_margin,
        )
        return await WorkingContextSummarizer(
            model=self._lc_helper._summary_model,
            prompt=self._lc_helper.summary_prompt,
            counter=self.token_counter, input_limit=limit, output_tokens=output_tokens,
            audit=self._audit, concurrency=self._summary_concurrency,
        ).summarize(messages_to_summarize)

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
    database: Any = None,
    session: Any = None,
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
        summary_prompt=role_summary_prompt(agent),
        token_counter=CalibratedTokenCounter(model, agent=agent),
        trim_tokens_to_summarize=settings.context_summary_input_tokens,
        agent=agent,
        window=profile_window(model) or settings.fallback_context_window,
        policy=policy,
        database=database,
        session=session,
        summary_output_tokens=settings.context_summary_output_tokens,
        summary_concurrency=settings.context_summary_concurrency,
        active_routes=approved_routes(settings.token_estimation_active_report)
        if settings.token_estimation_mode == "active" else frozenset(),
        dynamic_backend=True,
    )
