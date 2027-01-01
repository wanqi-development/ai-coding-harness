"""Compaction policy, graph integration, and checkpoint compatibility."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from deepagents._excluded_middleware import _apply_excluded_middleware
from deepagents.middleware.summarization import (
    SummarizationMiddleware,
    create_summarization_middleware,
)
from deepagents.profiles.harness.harness_profiles import _harness_profile_for_model
from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelRequest,
    ModelResponse,
)
from langchain.tools import tool
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, interrupt

from ai_coding_harness.agent import graph as graph_mod
from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware import adapters
from ai_coding_harness.agent.middleware.compaction_controller import (
    CompactionPolicy,
    ContextCompactionController,
)
from ai_coding_harness.agent.middleware.context_calibration import CalibratedTokenCounter
from ai_coding_harness.agent.middleware.context_tokens import (
    context_token_counter,
)
from ai_coding_harness.agent.middleware.fallback import FallbackMiddleware
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.middleware.summarization import (
    COMPACTION_STATE_KEY,
    HarnessSummarizationMiddleware,
    build_summarization,
)
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.agent.turn_context import TurnAccounting
from ai_coding_harness.config import Settings
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.server.output_run_context import current_logical_run
from tests.agent_middleware import graph_middleware

#: 真机上量到的那两格：qwen3.8-max 的窗口，与那轮单次输入的峰值
QWEN_WINDOW = 991808
PEAK_OF_THE_INCIDENT = 152_000


class _OpenAiFake(GenericFakeChatModel):
    """报 ``openai`` provider 的假模型 —— harness profile 是按 provider 名注册的。"""

    def _get_ls_params(self, **kwargs: object) -> dict[str, str]:
        return {"ls_provider": "openai"}


def _model(*, window: int | None = QWEN_WINDOW) -> GenericFakeChatModel:
    model = _OpenAiFake(messages=iter([AIMessage(content="ok")]))
    if window is not None:
        model.profile = {"max_input_tokens": window}
    return model


def _model_for_role(role: str) -> GenericFakeChatModel:
    """子智能体那条路用的模型工厂（``build_subagents`` 按角色取）。"""
    return _model()


def _backend() -> Any:
    """占位 backend：构造期只是被存下来，运行期才去解析。"""
    return SimpleNamespace()


def _settings(**overrides: Any) -> Settings:
    """不读 .env：这几条的断言不该被本机配置影响。"""
    return Settings(_env_file=None, **overrides)


def _summaries(stack: list[Any]) -> list[Any]:
    return [mw for mw in stack if isinstance(mw, SummarizationMiddleware)]


def _request(
    messages: list[BaseMessage],
    *,
    state: dict[str, Any] | None = None,
) -> ModelRequest:
    """``state`` 必须给：上游要从里面读上一次的压缩事件（``_summarization_event``）。"""
    return ModelRequest(
        model=_model(),
        messages=messages,
        state={"messages": messages, **(state or {})},
    )


def _long_history(blocks: int = 30) -> list[BaseMessage]:
    """一段够长的历史（每条 4000 个汉字 ≈ 2500 tokens，中文口径）。"""
    return [HumanMessage(content="甲" * 4000) for _ in range(blocks)]


def _tool_steps(count: int, *, chars: int = 4000) -> list[BaseMessage]:
    """造 ``count`` 轮「模型调一次工具 → 工具返回一大段」的历史。"""
    messages: list[BaseMessage] = []
    for index in range(count):
        call_id = f"c{index}"
        messages.append(
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": call_id,
                        "name": "read_file",
                        "args": {"path": f"/p/{index}.java"},
                    }
                ],
            )
        )
        messages.append(ToolMessage(content="甲" * chars, tool_call_id=call_id, name="read_file"))
    return messages


async def _ok_handler(request: ModelRequest) -> ModelResponse:
    return ModelResponse(result=[AIMessage(content="ok")])


@pytest.fixture
def logical_run():
    token = current_logical_run.set("run-1")
    try:
        yield
    finally:
        current_logical_run.reset(token)


class TestTrigger:
    @pytest.mark.parametrize("window", [32_000, 64_000, 128_000, 256_000])
    def test_retention_tracks_each_requests_available_budget(self, window):
        middleware = build_summarization(_model(window=window), _backend(), _settings())
        history = _long_history(32)
        request = _request(history)
        larger_prompt = request.override(system_message=SystemMessage(content="甲" * 18_000))
        initial = middleware._snapshot(request, history, None)
        reduced = middleware._snapshot(larger_prompt, history, None)
        assert initial["budget"] == window - 4_096 - 1_024
        assert reduced["candidate_cutoff"] > initial["candidate_cutoff"]
        for snapshot in (initial, reduced):
            cutoff = snapshot["candidate_cutoff"]
            target = snapshot["budget"] // 4
            assert 0 < cutoff < len(history)
            assert middleware.token_counter(history[cutoff:]) <= target
            assert middleware.token_counter(history[cutoff - 1:]) > target
        assert middleware._snapshot(request, history, None) == initial

    def test_retention_preserves_a_complete_tool_batch_at_the_boundary(self):
        middleware = build_summarization(_model(), _backend(), _settings())
        messages = [HumanMessage(id="old", content="old"), *_tool_steps(1)]
        # 预算仅能装下工具返回值时，需要连同对应的 AI 工具请求一起保留。
        budget = middleware.token_counter(messages[-1:]) * 4
        assert middleware._candidate(messages, None, budget=budget) == (1, ["old", "old"])

    @pytest.mark.parametrize("eligible", [False, True])
    async def test_turn_start_checks_reclaim_threshold(self, eligible, logical_run, monkeypatch):
        messages = _long_history(4)
        candidate_tokens = context_token_counter(messages[:3])
        threshold = candidate_tokens - 3_000 + (0 if eligible else 1)
        settings = _settings(context_compaction_policies=json.dumps({
            "default": {"min_reclaimable_tokens": threshold},
        }))
        middleware = build_summarization(_model(window=18_500), _backend(), settings)
        request = _request(messages)
        snapshot = middleware._snapshot(request, messages, None)
        assert 0.7 <= snapshot["usage_ratio"] < 0.85
        assert snapshot["candidate_tokens"] == candidate_tokens
        execute = AsyncMock(return_value=(messages[-1:], {"cutoff_index": 3, "file_path": "/archive"}))
        monkeypatch.setattr(middleware, "_execute_compaction", execute)
        handler = AsyncMock(side_effect=_ok_handler)
        response = await middleware.awrap_model_call(request, handler)
        assert execute.await_count == int(eligible)
        assert handler.await_args.args[0].system_message is None
        assert ("_summarization_event" in response.command.update) is eligible

    async def test_unfinished_tool_batch_skips_turn_start(self, logical_run, monkeypatch):
        middleware = build_summarization(_model(window=18_500), _backend(), _settings())
        messages = [*_long_history(4), *_tool_steps(1)[:1]]
        execute = AsyncMock()
        monkeypatch.setattr(middleware, "_execute_compaction", execute)
        response = await middleware.awrap_model_call(_request(messages), _ok_handler)
        assert response.command.update[COMPACTION_STATE_KEY]["checked_run_id"] == "run-1"
        execute.assert_not_awaited()

    def test_the_switch_turns_it_off(self):
        settings = _settings(context_summary_enabled=False)

        assert build_summarization(_model(), _backend(), settings) is None


class TestTheSummaryCallIsCapped:
    def test_ours_caps_the_summary_input(self):
        """③：摘要那次调用最多吃 ``context_summary_input_tokens``。"""
        middleware = build_summarization(_model(), _backend(), _settings())

        assert middleware._lc_helper.trim_tokens_to_summarize == 40_000

    def test_the_upstream_factory_leaves_it_uncapped(self):
        """③的对照：**上游工厂**给的是 ``None`` ＝完全不裁。

        这条不是测我们的代码，是把那个坑钉在测试里 —— 将来谁想「还是用回上游工厂吧」，
        这条会告诉他那一格的默认值是什么。
        """
        upstream = create_summarization_middleware(_model(window=None), _backend())

        assert upstream._lc_helper.trim_tokens_to_summarize is None


class TestIdentityAndExclusion:
    def test_the_counter_is_ours(self):
        middleware = build_summarization(_model(), _backend(), _settings())
        counter = middleware._lc_helper.token_counter

        # 计数器现在带一层「按模型真值校准」；没有样本时必须与原来的字符估算逐字一致。
        assert isinstance(counter, CalibratedTokenCounter)
        messages = _long_history(2)
        assert counter(messages) == context_token_counter(messages)

    def test_ours_survives_the_exclusion_that_drops_the_upstream_one(self):
        """④：排除是**按类精确匹配**的，所以子类实例不会被一起排掉。"""
        profile = _harness_profile_for_model(_model(), None)
        ours = build_summarization(_model(), _backend(), _settings())
        upstream = create_summarization_middleware(_model(), _backend())

        assert SummarizationMiddleware in profile.excluded_middleware
        kept = _apply_excluded_middleware(
            [upstream, ours], profile, matched_classes=set(), matched_names=set()
        )

        assert kept == [ours]
        assert isinstance(ours, SummarizationMiddleware)
        assert type(ours) is HarnessSummarizationMiddleware

    def test_the_name_is_not_the_upstream_alias(self):
        """字符串形式的排除（``"SummarizationMiddleware"``）也认不到我们这份。"""
        ours = build_summarization(_model(), _backend(), _settings())

        assert ours.name != "SummarizationMiddleware"


class TestPlacement:
    """摘要位于兜底外侧，工具裁剪由摘要中间件负责。"""

    def _captured_stack(self, monkeypatch, **options) -> list[Any]:
        seen: dict[str, Any] = {}

        def fake_create_deep_agent(**captured: Any) -> Any:
            seen.update(captured)
            return SimpleNamespace()

        monkeypatch.setattr(graph_mod, "create_deep_agent", fake_create_deep_agent)
        model = _model()
        backend = _backend()
        graph_mod.build_agent(
            model=model,
            backend=backend,
            tools=[],
            store=_backend(),
            checkpointer=_backend(),
            system_prompt="SYS",
            middleware=graph_middleware(MAIN_AGENT, model, backend=backend, **options),
        )
        return list(seen["middleware"])

    async def test_role_skills_are_budgeted_once_before_fallback(self, monkeypatch):
        stack = self._captured_stack(
            monkeypatch, settings=_settings(), fallback_model_for=lambda role, user_id: _model(),
        )

        stages = (RoleSkillsMiddleware, HarnessSummarizationMiddleware, FallbackMiddleware)
        selected = [mw for mw in stack if isinstance(mw, stages)]
        assert tuple(map(type, selected)) == stages
        skills, summary, _ = selected
        request = _request([HumanMessage(content="hello")], state={"skills_metadata": [{
            "name": "review", "description": "检查变更范围", "allowed_tools": [], "path": "/skills/review/SKILL.md",
        }]}).override(system_message=SystemMessage(content="SYS"))
        baseline = summary._budget(request)
        send = AsyncMock(side_effect=_ok_handler)
        result = await skills.awrap_model_call(request, lambda req: summary.awrap_model_call(req, send))
        send.assert_awaited_once()
        outbound = send.await_args.args[0]
        assert outbound.system_message.text.count("检查变更范围") == 1
        assert request.system_message.text == "SYS"
        assert result.command.update[COMPACTION_STATE_KEY]["budget"] == summary._budget(outbound) < baseline

    def test_the_main_agent_list_carries_only_ours(self, monkeypatch):
        assert [type(mw) for mw in _summaries(self._captured_stack(monkeypatch, settings=_settings()))] == [
            HarnessSummarizationMiddleware,
        ]

    def test_disabling_compression_leaves_no_summarization_middleware(self, monkeypatch):
        stack = self._captured_stack(monkeypatch, settings=_settings(context_summary_enabled=False))
        assert _summaries(stack) == []

    def test_a_subagent_gets_one_built_from_its_own_model(self, monkeypatch):
        seen: dict[str, Any] = {}

        def make_summary(model, backend, settings, *, agent, form, **kwargs):
            seen[agent] = model
            return build_summarization(model, backend, settings, agent=agent, form=form)

        monkeypatch.setattr(adapters, "build_summarization", make_summary)
        specs = build_subagents(
            tools_by_role={"coder": []},
            model_for=_model_for_role,
            middleware_for=lambda role, model: graph_middleware(role, model, settings=_settings(), backend=_backend()),
        )
        spec = specs[0]
        assert seen["coder"] is spec["model"]
        assert len(_summaries(spec["middleware"])) == 1

    def test_a_subagent_without_it_simply_does_not_compress(self):
        specs = build_subagents(
            tools_by_role={"coder": []},
            model_for=_model_for_role,
            middleware_for=lambda role, model: graph_middleware(
                role, model, settings=_settings(context_summary_enabled=False), backend=_backend(),
            ),
        )
        assert _summaries(specs[0]["middleware"]) == []


class TestSummaryPrompt:
    @pytest.mark.parametrize("role", ["main", "coder", "planner", "reviewer"])
    def test_roles_use_packaged_working_context_prompts(self, role):
        middleware = build_summarization(_model(), _backend(), _settings(), agent=role)
        prompt = middleware._lc_helper.summary_prompt
        assert ("Main Agent" if role == "main" else role.title()) + " Context Compaction" in prompt
        assert "Working Context" in prompt
        assert "Next Actions" in prompt
        assert "持久化" in prompt
        assert "原始" in prompt


@pytest.mark.parametrize(
    ("override", "turn_start", "batch_complete", "decision", "reason"),
    [
        ({"usage_ratio": 0.6999}, True, True, "deferred", "below_usage_threshold"),
        ({"candidate_cutoff": 0}, True, True, "deferred", "invalid_candidate_range"),
        ({}, True, False, "deferred", "incomplete_tool_batch"),
        ({"candidate_tokens": 6_999}, True, True, "deferred", "below_min_reclaimable_tokens"),
        ({}, True, True, "approved", "all_conditions_satisfied"),
        ({"usage_ratio": 0.8499}, False, True, "deferred", "not_turn_start"),
        ({"usage_ratio": 0.85}, False, True, "forced", "emergency_threshold"),
        ({"budget": 0}, False, True, "forced", "no_input_budget"),
    ],
)
def test_controller_checks_objective_metrics(override, turn_start, batch_complete, decision, reason):
    controller = ContextCompactionController(CompactionPolicy())
    snapshot = {"usage_ratio": 0.7, "candidate_tokens": 7_000, "candidate_cutoff": 2, **override}
    result = controller.decide(snapshot, turn_start=turn_start, batch_complete=batch_complete)
    assert (result["decision"], result["reason"]) == (decision, reason)
    assert result["trigger"] == ("emergency" if decision == "forced" else "turn_start")
    if decision == "approved":
        assert result["reclaimable_tokens"] == 4_000


def test_policy_is_per_agent_with_fallback_window():
    settings = _settings(
        context_compaction_policies=json.dumps(
            {
                "default": {"usage_threshold": 0.72, "redundancy_threshold": 0.9},
                "main": {"min_calls": 3, "min_reclaimable_tokens": 5_000},
                "qa": {"usage_threshold": 0.8, "min_new_tokens": 20_000},
                "coder": {"usage_threshold": 0.68},
            }
        )
    )
    qa = build_summarization(_model(window=None), _backend(), settings, agent="main", form="qa")
    coder = build_summarization(_model(), _backend(), settings, agent="coder")
    assert qa._window == settings.fallback_context_window
    assert qa._controller.policy == CompactionPolicy(usage_threshold=0.8, min_reclaimable_tokens=5_000)
    assert coder._controller.policy == CompactionPolicy(usage_threshold=0.68)


def _small_window_settings():
    return _settings(
        context_compaction_policies=json.dumps(
            {
                "default": {
                    "output_reserve": 0,
                    "safety_margin": 0,
                    "summary_tokens": 25,
                    "min_reclaimable_tokens": 100,
                }
            }
        ),
    )


async def test_compacts_before_first_model_and_preserves_checkpoint(monkeypatch, logical_run):
    class ScriptedModel(_OpenAiFake):
        def bind_tools(self, tools, **kwargs):
            assert {t.name for t in tools} == {"check_current_task"}
            return self

    history = [
        HumanMessage(id="old", content="甲" * 5000),
        AIMessage(id="old-answer", content="previous decision"),
        HumanMessage(id="recent", content="Continue and preserve the result of the check"),
    ]
    seen = []

    @tool
    async def check_current_task() -> str:
        """Check the current task."""
        seen.append("checked")
        return "active task result"

    model = ScriptedModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "check", "name": "check_current_task", "args": {}},
                    ],
                ),
                AIMessage(content="continued"),
            ]
        )
    )
    model.profile = {"max_input_tokens": 4_500}
    middleware = build_summarization(model, _backend(), _small_window_settings())

    async def summarize(messages):
        assert not seen
        assert messages[0].id == "old"
        return "summary of previous work"

    monkeypatch.setattr(middleware, "_acreate_summary", summarize)
    monkeypatch.setattr(
        middleware,
        "_aoffload_inline_media",
        AsyncMock(
            side_effect=lambda backend, messages: (messages, 0),
        ),
    )
    archive = AsyncMock(return_value="/conversation_history/test.md")
    monkeypatch.setattr(middleware, "_aoffload_to_backend", archive)
    graph = create_agent(
        model, tools=[check_current_task], middleware=[middleware], checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "test"}}
    result = await graph.ainvoke({"messages": history}, config)
    checkpoint = (await graph.aget_state(config)).values
    assert seen == ["checked"]
    assert checkpoint[COMPACTION_STATE_KEY]["checked_run_id"] == "run-1"
    archive.assert_awaited_once()
    assert checkpoint["_summarization_event"]["cutoff_index"] == 1
    assert "since_compaction" not in checkpoint[COMPACTION_STATE_KEY]
    assert "cooldown" not in checkpoint[COMPACTION_STATE_KEY]
    assert result["messages"][0].id == "old"  # complete raw history stays in the checkpoint
    assert result["messages"][-1].content == "continued"


async def test_graph_resume_over_threshold_waits_for_the_next_run(monkeypatch, logical_run):
    class ScriptedModel(_OpenAiFake):
        def bind_tools(self, tools, **kwargs):
            return self

    @tool
    async def lookup() -> str:
        """Return a large result after approval."""
        interrupt({"kind": "approval"})
        return "甲" * 3_500

    model = ScriptedModel(messages=iter([
        AIMessage(content="", tool_calls=[{"id": "lookup", "name": "lookup", "args": {}}]),
        AIMessage(content="done"),
    ]))
    model.profile = {"max_input_tokens": 18_500}
    middleware = build_summarization(model, _backend(), _settings())
    execute = AsyncMock()
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    graph = create_agent(model, tools=[lookup], middleware=[middleware], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "resume"}}
    await graph.ainvoke({"messages": _long_history(3)}, config)
    checkpoint = (await graph.aget_state(config)).values
    assert checkpoint[COMPACTION_STATE_KEY]["checked_run_id"] == "run-1"
    await graph.ainvoke(Command(resume=True), config)
    resumed = (await graph.aget_state(config)).values
    assert 0.70 <= resumed[COMPACTION_STATE_KEY]["usage_ratio"] < 0.85
    assert resumed[COMPACTION_STATE_KEY]["candidate_tokens"] >= 7_000
    assert resumed["messages"][-1].content == "done"
    execute.assert_not_awaited()


async def test_same_run_does_not_recheck_after_binding_or_resume(monkeypatch, logical_run):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings())
    first = await middleware.awrap_model_call(_request(_long_history(1)), _ok_handler)
    # 模拟工作区绑定、交接或审批恢复后重新装配主控，历史已超过普通阈值。
    rebuilt = build_summarization(_model(window=18_500), _backend(), _settings(), form="coding")
    execute = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(rebuilt, "_execute_compaction", execute)
    history = _long_history(4)
    same = await rebuilt.awrap_model_call(_request(history, state=first.command.update), _ok_handler)
    execute.assert_not_awaited()
    current_logical_run.set("run-2")
    second = await rebuilt.awrap_model_call(_request(history, state=same.command.update), _ok_handler)
    await rebuilt.awrap_model_call(_request(history, state=second.command.update), _ok_handler)
    execute.assert_awaited_once()
    assert second.command.update[COMPACTION_STATE_KEY]["checked_run_id"] == "run-2"


async def test_restored_accounting_prevents_legacy_checkpoint_recheck(monkeypatch, logical_run):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings())
    accounting = TurnAccounting(calls_by_role={MAIN_AGENT: (1, 0)})
    monkeypatch.setattr(
        "ai_coding_harness.agent.middleware.summarization.current_turn",
        lambda: SimpleNamespace(accounting=accounting),
    )
    execute = AsyncMock()
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    await middleware.awrap_model_call(_request(_long_history(4)), _ok_handler)
    execute.assert_not_awaited()


@pytest.mark.parametrize("agent", [MAIN_AGENT])
async def test_only_emergency_inside_main_turn(monkeypatch, logical_run, agent):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings(), agent=agent)
    state = {COMPACTION_STATE_KEY: {"checked_run_id": "run-1"}} if agent == MAIN_AGENT else {}
    execute = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    await middleware.awrap_model_call(_request(_long_history(4), state=state), _ok_handler)
    execute.assert_not_awaited()
    with pytest.raises(TurnStop):
        await middleware.awrap_model_call(_request(_long_history(5), state=state), _ok_handler)
    execute.assert_awaited_once()


@pytest.mark.parametrize("failure", ["summary_error", "insufficient_savings"])
async def test_ordinary_compaction_failure_keeps_original_history(monkeypatch, failure, logical_run):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings())
    messages = _long_history(4)
    execute = AsyncMock(return_value=(messages[1:], {}))
    if failure == "summary_error":
        execute.side_effect = RuntimeError("summary unavailable")
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    handler = AsyncMock(side_effect=_ok_handler)

    result = await middleware.awrap_model_call(_request(messages), handler)

    execute.assert_awaited_once()
    assert handler.await_args.args[0].messages == messages
    assert "_summarization_event" not in result.command.update


async def test_emergency_compacts_without_an_agent_request(monkeypatch):
    middleware = build_summarization(_model(window=16_500), _backend(), _settings())
    history = _long_history(4)
    monkeypatch.setattr(middleware, "_acreate_summary", AsyncMock(return_value="summary"))
    monkeypatch.setattr(
        middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, msgs: (msgs, 0))
    )
    archive = AsyncMock(return_value="/conversation_history/test.md")
    monkeypatch.setattr(middleware, "_aoffload_to_backend", archive)
    handler = AsyncMock(side_effect=_ok_handler)

    result = await middleware.awrap_model_call(_request(history), handler)

    event = result.command.update["_summarization_event"]
    assert event["cutoff_index"] == 3
    assert handler.await_args.args[0].messages == [event["summary_message"], history[-1]]
    archive.assert_awaited_once()


async def test_old_approval_cannot_trigger_mid_turn_compaction(logical_run, monkeypatch):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings())
    tool = "request_context_compaction"
    messages = [
        *_long_history(4),
        AIMessage(content="", tool_calls=[{"id": "old", "name": tool, "args": {}}]),
        ToolMessage(content="approved", name=tool, tool_call_id="old", artifact={"decision": "approved"}),
    ]
    execute = AsyncMock()
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    state = {COMPACTION_STATE_KEY: {"checked_run_id": "run-1"}}
    await middleware.awrap_model_call(_request(messages, state=state), _ok_handler)
    execute.assert_not_awaited()


async def test_next_turn_can_compact_again_despite_legacy_cooldown(monkeypatch, logical_run):
    middleware = build_summarization(_model(window=4_500), _backend(), _small_window_settings())
    previous = {
        "cutoff_index": 1,
        "summary_message": HumanMessage(content="previous summary"),
        "file_path": "/conversation_history/first.md",
    }
    history = [
        HumanMessage(id="old", content="already summarized"),
        HumanMessage(id="next", content="甲" * 5_100),
        HumanMessage(id="recent", content="continue"),
    ]
    state = {
        "_summarization_event": previous,
        COMPACTION_STATE_KEY: {"cooldown": True, "since_compaction": {"calls": 1, "raw_count": 1}},
    }
    monkeypatch.setattr(middleware, "_acreate_summary", AsyncMock(return_value="updated summary"))
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, msgs: (msgs, 0)))
    monkeypatch.setattr(middleware, "_aoffload_to_backend", AsyncMock(return_value="/conversation_history/next.md"))
    result = await middleware.awrap_model_call(_request(history, state=state), _ok_handler)
    assert result.command.update["_summarization_event"]["cutoff_index"] == 2
    assert "cooldown" not in result.command.update[COMPACTION_STATE_KEY]


async def test_legacy_trim_event_is_ignored_while_summary_event_applies():
    middleware = build_summarization(_model(), _backend(), _settings())
    history = [HumanMessage(content="earlier"), *_tool_steps(1)]
    history[1].tool_calls[0]["args"]["content"] = "original argument " * 300
    summary = HumanMessage(content="old summary")
    sent = []

    async def handler(request):
        sent.extend(request.messages)
        return await _ok_handler(request)

    result = await middleware.awrap_model_call(
        _request(
            history,
            state={
                "_summarization_event": {
                    "cutoff_index": 1,
                    "summary_message": summary,
                    "file_path": None,
                },
                "_context_trim_event": {
                    "version": 1,
                    "trimmed_result_ids": ["c0"],
                    "compacted_arg_ids": ["c0"],
                },
            },
        ),
        handler,
    )
    assert sent[0] is summary
    assert sent[1:] == history[1:]
    assert "_context_trim_event" not in result.command.update


async def test_emergency_refuses_to_cut_an_unfinished_tool_batch():
    model = _model(window=1_000)
    middleware = build_summarization(model, _backend(), _small_window_settings())
    messages = [*_long_history(2), *_tool_steps(1)[:1]]
    handler = AsyncMock()
    with pytest.raises(TurnStop) as stopped:
        await middleware.awrap_model_call(_request(messages), handler)
    assert stopped.value.extra["compaction_failure"] == "no_safe_cutoff"
    handler.assert_not_awaited()


async def test_provider_overflow_retries_once_after_emergency_compaction(monkeypatch, logical_run):
    middleware = build_summarization(_model(window=20_000), _backend(), _small_window_settings())
    history = _long_history(3)
    summary = HumanMessage(content="summary")
    event = {"summary_message": summary, "cutoff_index": 1, "file_path": "/archive"}
    execute = AsyncMock(return_value=([summary, *history[1:]], event))
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    handler = AsyncMock(side_effect=[
        ContextOverflowError("provider rejected request"),
        ModelResponse(result=[AIMessage(content="ok")]),
    ])
    state = {COMPACTION_STATE_KEY: {"checked_run_id": "run-1"}}
    result = await middleware.awrap_model_call(_request(history, state=state), handler)
    execute.assert_awaited_once()
    assert handler.await_count == 2
    assert handler.await_args.args[0].messages == [summary, *history[1:]]
    assert result.command.update["_summarization_event"] == event


async def test_provider_overflow_falls_back_to_emergency_and_pauses_on_failure(monkeypatch):
    middleware = build_summarization(_model(window=20_000), _backend(), _small_window_settings())
    handler = AsyncMock(side_effect=ContextOverflowError("provider rejected request"))
    execute = AsyncMock(side_effect=RuntimeError("summary unavailable"))
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    with pytest.raises(TurnStop) as stopped:
        await middleware.awrap_model_call(_request(_long_history(3)), handler)
    assert stopped.value.extra["compaction_failure"] == "compaction_failed"
    execute.assert_awaited_once()
    handler.assert_awaited_once()
