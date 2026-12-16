"""Project-specific context compaction."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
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
from langchain.tools import ToolRuntime, tool
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.compaction_controller import (
    CompactionPolicy,
    CompactionRequest,
    ContextCompactionController,
)
from ai_coding_harness.agent.middleware.context_calibration import CalibratedTokenCounter
from ai_coding_harness.agent.reasoning_history import strip_reasoning_history
from ai_coding_harness.agent.turn_context import current_task
from ai_coding_harness.config import Settings
from ai_coding_harness.observability.execution_audit import current_recorder
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.context import get_configurable, get_redact_terms

logger = logging.getLogger(__name__)

COMPACTION_STATE_KEY = "_context_compaction"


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
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._agent = agent
        self._window = window
        self._controller = ContextCompactionController(policy)
        self.tools = [self._build_request_tool()]

    def _build_request_tool(self) -> BaseTool:
        @tool(args_schema=CompactionRequest, response_format="content_and_artifact")
        async def request_context_compaction(
            runtime: ToolRuntime,
            estimated_redundancy_ratio: float,
            confidence: str,
            candidate_message_ids: list[str] | None = None,
            reason: list[str] | None = None,
            phase_boundary: bool = False,
        ) -> tuple[str, dict[str, Any]]:
            """Request compaction of historical context at a completed task or phase boundary."""
            snapshot = runtime.state.get(COMPACTION_STATE_KEY) or {}
            candidate_ids = candidate_message_ids or []
            decision = self._controller.decide(snapshot, candidate_ids)
            self._audit(
                "request",
                **decision,
                estimated_redundancy_ratio=estimated_redundancy_ratio,
                confidence=confidence,
                phase_boundary=phase_boundary,
                request_reason=[redact(item, get_redact_terms()) for item in reason or []],
                tool_call_id=runtime.tool_call_id,
            )
            return json.dumps(decision), {
                "decision": decision["decision"],
                "candidate_ids": candidate_ids,
            }

        return request_context_compaction

    def _audit(self, stage: str, **fields: Any) -> None:
        if audit := current_recorder():
            audit.record(
                actor=self._agent, kind="decision", name="context_compaction",
                status=stage, detail=fields,
            )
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
                    **fields,
                },
                ensure_ascii=False,
                default=str,
            ),
            extra={"agent": self._agent},
        )

    def _budget(self, request: ModelRequest) -> int:
        policy = self._controller.policy
        configured_output = getattr(request.model, "max_tokens", None) or 0
        overhead = self._count_tokens([], request.system_message, request.tools)
        return max(
            0,
            self._window
            - overhead
            - max(policy.output_reserve, configured_output)
            - policy.safety_margin,
        )

    def _candidate(
        self,
        messages: list[Any],
        previous_event: dict[str, Any] | None,
        *,
        limit: int | None = None,
    ) -> tuple[int, list[str]]:
        """
        Determine the candidate prefix to summarize.
        Exceptional situations, return empty candidate, but nearly never happens.
        """
        cutoff = min(self._determine_cutoff_index(messages), max(0, len(messages) - 1))
        if limit is not None:
            if limit > cutoff or isinstance(messages[limit], ToolMessage):
                return 0, []
            cutoff = limit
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
        cutoff: int,
        refs: list[str],
        cooldown: dict[str, int] | None,
        *,
        has_summary: bool,
    ) -> dict[str, Any]:
        # 纯上下文的token数量
        history_tokens = self._count_tokens(messages, None, None)
        # 可使用的总的token数，去除系统提示词，工具信息，输出。安全余量
        budget = self._budget(request)
        return {
            "usage_ratio": history_tokens / max(1, budget),
            "budget": budget,
            "history_tokens": history_tokens,
            "candidate_ids": refs,
            "candidate_cutoff": cutoff,
            "candidate_tokens": (
                self._count_tokens(messages[int(has_summary) : cutoff], None, None) if cutoff else 0
            ),
            "cooldown": self._cooling_down(request.state.get("messages", []), cooldown),
        }

    def _cooling_down(self, messages: list[Any], cooldown: dict[str, int] | None) -> bool:
        if cooldown is None:
            return False
        policy = self._controller.policy
        return (
            cooldown["calls"] < policy.min_calls
            or self._count_tokens(messages[cooldown["raw_count"] :], None, None)
            < policy.min_new_tokens
        )

    @staticmethod
    def _completed_batch(messages: list[Any]) -> list[ToolMessage] | None:
        results: list[ToolMessage] = []
        for message in reversed(messages):
            if isinstance(message, ToolMessage):
                results.append(message)
                continue
            if isinstance(message, AIMessage) and message.tool_calls:
                expected = {call["id"] for call in message.tool_calls}
                if expected != {result.tool_call_id for result in results}:
                    return None
            break
        return results

    def _notice(
        self, request: ModelRequest, snapshot: dict[str, Any], messages: list[Any], cutoff: int
    ) -> ModelRequest:
        policy = self._controller.policy
        if snapshot["usage_ratio"] < policy.usage_threshold or not cutoff or snapshot["cooldown"]:
            return request
        base = request.system_message
        note = (
            "Context is above the compaction review threshold. Consider whether the "
            f"historical prefix ({cutoff} messages, ending with a {messages[cutoff - 1].type} "
            "message) can be summarized without losing active work. If so, request "
            "`request_context_compaction` with "
            f"candidate_message_ids={json.dumps(snapshot['candidate_ids'])}."
        )
        if base is None:
            system = SystemMessage(content=note)
        elif isinstance(base.content, str):
            system = base.model_copy(update={"content": f"{base.content}\n\n{note}"})
        else:
            system = base.model_copy(
                update={"content": [*base.content, {"type": "text", "text": note}]}
            )
        return request.override(system_message=system)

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
        raw_history = state.get("messages", [])
        previous = state.get("_summarization_event")
        messages = self._get_effective_messages(request)
        stored = state.get(COMPACTION_STATE_KEY) or {}
        cooldown = stored.get("since_compaction")
        # 拿到有效消息的范围id，以及保留的索引坐标
        cutoff, refs = self._candidate(messages, previous)
        snapshot = self._snapshot(
            request, messages, cutoff, refs, cooldown, has_summary=bool(previous)
        )
        batch = self._completed_batch(raw_history)
        approved = next(
            (
                item.artifact
                for item in batch or []
                if item.name == "request_context_compaction"
                and isinstance(item.artifact, dict)
                and item.artifact.get("decision") in {"approved", "forced"}
            ),
            None,
        )
        decision = self._controller.decide(
            snapshot, [], force_reason="no_input_budget" if not snapshot["budget"] else None
        )
        compact_cutoff = cutoff
        if approved is not None and decision["decision"] != "forced":
            accepted_cutoff, accepted_refs = self._candidate(
                messages, previous, limit=stored.get("candidate_cutoff")
            )
            checked = self._snapshot(
                request,
                messages,
                accepted_cutoff,
                accepted_refs,
                cooldown,
                has_summary=bool(previous),
            )
            decision = self._controller.decide(checked, approved["candidate_ids"])
            if decision["decision"] == "approved":
                compact_cutoff = accepted_cutoff
            self._audit("revalidated", **decision)
        update: dict[str, Any] = {}
        sent = request
        if decision["decision"] == "deferred":
            sent = self._notice(request, snapshot, messages, cutoff)
            if sent is not request:
                snapshot = self._snapshot(
                    sent, messages, cutoff, refs, cooldown, has_summary=bool(previous)
                )
                decision = self._controller.decide(
                    snapshot, [], force_reason="no_input_budget" if not snapshot["budget"] else None
                )
        response = None
        if decision["decision"] == "deferred":
            try:
                response = await handler(sent.override(messages=messages))
            except ContextOverflowError:
                decision = self._controller.decide(
                    snapshot, refs, force_reason="provider_context_overflow"
                )

        execution = None
        if decision["decision"] != "deferred":
            forced = decision["decision"] == "forced"
            if forced:
                self._audit("decision", **decision)
            if batch is None or not compact_cutoff:
                self._pause("no_safe_cutoff", snapshot)
            started = time.perf_counter()
            try:
                compacted, event = await self._execute_compaction(request, messages, compact_cutoff)
                after = self._count_tokens(compacted, None, None)
                saved = snapshot["history_tokens"] - after
                min_saved = 1 if forced else max(1, self._controller.policy.min_reclaimable_tokens)
                if saved < min_saved or after > self._budget(request):
                    raise ContextOverflowError("Compaction did not reclaim enough context")
            except Exception:
                logger.warning("Context compaction failed for %s", self._agent, exc_info=True)
                self._audit("failed", decision="forced" if forced else "approved")
                if forced:
                    self._pause("compaction_failed", snapshot)
                sent = request
            else:
                sent = request
                messages = compacted
                update["_summarization_event"] = event
                cooldown = {"raw_count": len(raw_history), "calls": 0}
                cutoff, refs = self._candidate(compacted, event)
                snapshot = self._snapshot(sent, messages, cutoff, refs, cooldown, has_summary=True)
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
                response = await handler(sent.override(messages=messages))
            except ContextOverflowError:
                self._pause("provider_context_overflow", snapshot)
        self._record_usage(response, self._count_tokens(messages, sent.system_message, sent.tools))
        if execution is not None:
            self._audit("executed", **execution)
        if cooldown is not None:
            cooldown = {**cooldown, "calls": cooldown["calls"] + 1}
            snapshot["since_compaction"] = cooldown
            snapshot["cooldown"] = self._cooling_down(raw_history, cooldown)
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
        return await super()._acreate_summary(
            cleaned if cleaned is not None else messages_to_summarize
        )

    def _record_usage(self, response: Any, estimated: int) -> None:
        """把「这份消息的估算 vs 供应商真值」交给校准器；没有用量就什么也不做。"""
        recorder = getattr(self.token_counter, "record", None)
        if callable(recorder):
            recorder(response, estimated)


def profile_window(model: Any) -> int | None:
    """模型 profile 里的 ``max_input_tokens``；没有（或不是正整数）就 ``None``。

    这一格由 ``agent/llm.py::_model_from`` 按解析出来的窗口写进去。**写不进去就没有
    fraction 可用** —— 上游 ``__init__`` 见到 fraction 而拿不到 profile 会直接 ``ValueError``，
    所以下面那份取值必须按它分档。
    """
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
    policy = CompactionPolicy(
        **{
            **policies.get("default", {}),
            **policies.get(agent, {}),
            **(policies.get(form, {}) if form else {}),
        }
    )
    return HarnessSummarizationMiddleware(
        model,
        backend=backend,
        trigger=None,
        keep=("tokens", settings.context_summary_keep_tokens),
        summary_prompt=HARNESS_SUMMARY_PROMPT,
        token_counter=CalibratedTokenCounter(model, agent=agent),
        trim_tokens_to_summarize=settings.context_summary_input_tokens,
        agent=agent,
        window=profile_window(model) or settings.fallback_context_window,
        policy=policy,
    )
