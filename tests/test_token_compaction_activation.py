import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.assembly import TokenObservationMiddleware
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.middleware.summarization import (
    COMPACTION_STATE_KEY,
    build_summarization,
)
from ai_coding_harness.agent.tokens.calibration import build_profile, profile_key
from ai_coding_harness.agent.tokens.compaction import prepare_compaction_counter
from ai_coding_harness.agent.tokens.estimator import TokenEstimator
from ai_coding_harness.agent.tokens.model_observation import ObservedChatOpenAI
from ai_coding_harness.agent.tokens.persistence import ShadowCalibration, current_calibration
from ai_coding_harness.agent.tokens.recorder import Attempt
from ai_coding_harness.agent.tokens.registry import TokenizerRegistry, TokenizerSelection
from ai_coding_harness.agent.tokens.replay import replay
from ai_coding_harness.agent.tokens.tokenizers.local import LocalTokenizer
from ai_coding_harness.config import Settings
from ai_coding_harness.server.output_run_context import current_logical_run
from tests.agent_middleware import graph_middleware
from tests.test_token_replay import lines, sample


class LocalRegistry(TokenizerRegistry):
    def select(self, route):
        return TokenizerSelection(
            LocalTokenizer("fixture", "fixture-v1", lambda text: len(text)),
            "openai",
            route.requested_model,
        )


@pytest.fixture
def route_setup(tmp_path):
    model = ObservedChatOpenAI(model="gpt-4o", api_key="test", base_url="https://gateway.test/v1")
    model._token_estimator = TokenEstimator(LocalRegistry())
    messages = [HumanMessage(content="message " * 120, id=f"m{i}") for i in range(6)]
    request = ModelRequest(
        model=model,
        system_message=SystemMessage(content="system"),
        messages=messages,
        state={"messages": messages},
    )
    preview = model.token_estimation_preview(request)
    key = profile_key(preview.calibration_key)
    report = replay(
        lines(sample(i, preview.calibration_key) for i in range(75)),
        real_samples=True,
    )
    assert key in report["eligible_routes"]
    path = tmp_path / "activation.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return model, request, preview, key, path


@pytest.fixture
async def service(route_setup):
    _, _, preview, key, _ = route_setup
    profile = build_profile(key, [(1000, 2000)] * 50, version=67)

    class Repository:
        stored = profile

        async def load(self, _):
            return self.stored

    backend = Repository()
    service = ShadowCalibration(backend)
    service.start()
    service.estimate(preview)
    await service.wait_idle()
    token = current_calibration.set(service)
    try:
        yield service, backend
    finally:
        current_calibration.reset(token)
        await service.close()


def _middleware(setup, *, mode="active", ratio=0.75, report=True):
    model, _, preview, _, path = setup
    fixed = sum(preview.component_tokens[k] for k in ("system", "tools", "schema")) * 2
    history = preview.raw_tokens * 2 - fixed
    model.profile = {"max_input_tokens": round(history / ratio) + fixed}
    settings = Settings(
        _env_file=None,
        token_estimation_mode=mode,
        token_estimation_active_report=path if report else None,
        context_compaction_policies=json.dumps(
            {
                "default": {
                    "output_reserve": 0,
                    "safety_margin": 0,
                    "summary_tokens": 10,
                    "min_reclaimable_tokens": 100,
                }
            }
        ),
    )
    return build_summarization(model, SimpleNamespace(), settings)


async def _handler(_):
    return ModelResponse(result=[AIMessage(content="ok")])


@pytest.mark.parametrize(
    ("mode", "report", "counter"),
    [
        ("active", True, "active"),
        ("active", False, "legacy"),
        ("shadow", True, "legacy"),
        ("legacy", True, "legacy"),
    ],
)
async def test_route_activation_and_global_rollback(route_setup, service, mode, report, counter):
    _, request, _, _, _ = route_setup
    middleware = _middleware(route_setup, mode=mode, report=report)
    result = await middleware.awrap_model_call(request, _handler)
    state = result.command.update[COMPACTION_STATE_KEY]
    assert state.get("counter", "legacy") == counter
    if counter == "active":
        assert state["profile_version"] == 67
        assert "summary_message" not in result.command.update
        assert state["history_tokens"] > 10000


async def test_active_uses_center_once_and_freezes_profile_for_slices(route_setup, service):
    _, request, preview, key, _ = route_setup
    cache, _ = service
    cache._put(key, replace(build_profile(key, [(1000, 2000)] * 50, version=67), margin=0.25))
    counter = prepare_compaction_counter(request, frozenset([key]))
    assert counter is not None
    assert sum(counter.counts(request, request.messages)) == preview.raw_tokens * 2
    before = counter.history(request.messages[2:])
    cache._put(key, build_profile(key, [(1000, 3000)] * 50, version=68))
    assert counter.profile.version == 67
    assert counter.history(request.messages[2:]) == before
    assert prepare_compaction_counter(request, frozenset([key])).profile.version == 68


async def test_unapproved_protocol_stale_and_sparse_profiles_remain_in_shadow(route_setup, service):
    model, request, _, key, _ = route_setup
    cache, repository = service
    other = model.model_copy(update={"use_responses_api": True})
    assert prepare_compaction_counter(request.override(model=other), frozenset([key])) is None
    assert prepare_compaction_counter(request, frozenset(["other route"])) is None
    repository.stored = build_profile(key, [(1000, 2000)] * 49, version=68)
    cache._put(key, repository.stored, delay=0)
    assert prepare_compaction_counter(request, frozenset([key])) is None
    await cache.wait_idle()
    assert prepare_compaction_counter(request, frozenset([key])) is None


@pytest.mark.parametrize(("pressure", "runs"), [(0.69, False), (0.75, False), (0.86, True)])
async def test_active_respects_existing_thresholds(
    route_setup, service, pressure, runs, monkeypatch
):
    _, request, _, _, _ = route_setup
    middleware = _middleware(route_setup, ratio=pressure)

    async def summarize(_request, messages, cutoff):
        summary = HumanMessage(content="summary", id="summary")
        return [summary, *messages[cutoff:]], {
            "summary_message": summary,
            "cutoff_index": cutoff,
            "file_path": "/summary",
        }

    execute = AsyncMock(side_effect=summarize)
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    handler = AsyncMock(side_effect=_handler)
    result = await middleware.awrap_model_call(request, handler)
    assert (execute.await_count == 1) is runs
    assert result.command.update[COMPACTION_STATE_KEY]["counter"] == "active"
    assert handler.await_count == 1


async def test_normal_active_compaction_at_turn_start_requires_net_savings(
    route_setup, service, monkeypatch
):
    _, request, _, key, _ = route_setup
    middleware = _middleware(route_setup, ratio=0.75)
    active = prepare_compaction_counter(request, frozenset([key]))
    offered = middleware._snapshot(request, request.messages, None, active=active)
    assert offered["candidate_ids"]
    handler = AsyncMock(side_effect=_handler)
    attempt = AsyncMock(return_value=(request.messages, {}))
    monkeypatch.setattr(middleware, "_execute_compaction", attempt)
    token = current_logical_run.set("active-turn")
    try:
        result = await middleware.awrap_model_call(request, handler)
    finally:
        current_logical_run.reset(token)
    attempt.assert_awaited_once()
    assert "_summarization_event" not in result.command.update
    assert handler.await_args.args[0].messages == request.messages


async def test_active_preserves_tool_batches_and_forced_summary_failure(
    route_setup, service, monkeypatch
):
    _, request, _, key, _ = route_setup
    middleware = _middleware(route_setup, ratio=0.92)
    tool_call = AIMessage(
        content="",
        id="caller",
        tool_calls=[
            {"name": "read", "args": {}, "id": "a"},
            {"name": "read", "args": {}, "id": "b"},
        ],
    )
    messages = [
        *request.messages[:3],
        tool_call,
        ToolMessage(content="x" * 1000, tool_call_id="a"),
        ToolMessage(content="y" * 1000, tool_call_id="b"),
        *request.messages[3:],
    ]
    request = request.override(messages=messages, state={"messages": messages})
    active = prepare_compaction_counter(request, frozenset([key]))
    snapshot = middleware._snapshot(request, messages, None, active=active)
    assert snapshot["candidate_cutoff"]
    assert not isinstance(messages[snapshot["candidate_cutoff"]], ToolMessage)
    fail = AsyncMock(side_effect=RuntimeError("summary failed"))
    monkeypatch.setattr(middleware, "_execute_compaction", fail)
    handler = AsyncMock(side_effect=_handler)
    with pytest.raises(TurnStop) as result:
        await middleware.awrap_model_call(request, handler)
    assert result.value.extra["compaction_failure"] == "compaction_failed"
    handler.assert_not_awaited()


async def test_multimodal_and_changed_tokenizer_profile_are_ineligible(route_setup, service):
    _, request, preview, key, _ = route_setup
    images = [
        HumanMessage(
            content=[{"type": "image_url", "image_url": {"url": "https://example.test/image.png"}}]
        )
    ]
    assert prepare_compaction_counter(request.override(messages=images), frozenset([key])) is None
    next_key = profile_key(
        (*preview.calibration_key[:4], "different-version", preview.calibration_key[5])
    )
    assert prepare_compaction_counter(request, frozenset([next_key])) is None


@pytest.mark.parametrize("mode", ["shadow", "active"])
async def test_skill_prompt_is_shared_by_budget_preflight_and_model(route_setup, service, mode):
    model, request, _, key, path = route_setup
    model.profile = {"max_input_tokens": 100_000}
    stack = graph_middleware(
        "coder", model, backend=SimpleNamespace(),
        settings=Settings(_env_file=None, token_estimation_mode=mode, token_estimation_active_report=path),
    )
    skills = next(mw for mw in stack if isinstance(mw, RoleSkillsMiddleware))
    observation = next(mw for mw in stack if isinstance(mw, TokenObservationMiddleware))
    summary = stack[stack.index(observation) + 1]
    assert stack.index(skills) < stack.index(observation)

    async def send(outbound):
        assert outbound.system_message.text.count("本轮分配给当前角色的技能") == 1
        attempt = Attempt(streaming=False)
        estimate, fingerprint = model.token_preview_observation(outbound)
        assert attempt.preflight_fingerprint == fingerprint
        assert attempt.preflight["estimate"]["raw_tokens"] == estimate.raw_tokens
        if mode == "active":
            counter = prepare_compaction_counter(outbound, frozenset([key]))
            overhead = counter.counts(outbound, outbound.messages)[1]
            assert attempt.preflight["counter"] == "active"
            assert attempt.preflight["history_budget"] == summary._input_limit(outbound) - overhead
        else:
            assert attempt.preflight["history_budget"] == summary._budget(outbound) < summary._budget(request)
        return await _handler(outbound)

    await skills.awrap_model_call(
        request, lambda req: observation.awrap_model_call(req, lambda observed: summary.awrap_model_call(observed, send))
    )
    assert request.system_message.content == "system"


async def test_failed_refresh_keeps_profile_for_shadow_only(route_setup, service):
    _, request, preview, key, _ = route_setup
    cache, _ = service
    cache._put(key, None, delay=5)
    assert cache.estimate(preview).sample_count == 50
    assert prepare_compaction_counter(request, frozenset([key])) is None


async def test_incompatible_summary_rechecks_policy_before_any_resend(
    route_setup, service, monkeypatch
):
    _, request, _, _, _ = route_setup
    middleware = _middleware(route_setup, ratio=0.86)
    summary = HumanMessage(
        content=[
            {"type": "image_url", "image_url": {"url": "https://example.test/image.png"}},
        ]
    )
    execute = AsyncMock(
        return_value=(
            [summary, request.messages[-1]],
            {"summary_message": summary, "cutoff_index": 5},
        )
    )
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    handler = AsyncMock(side_effect=_handler)
    result = await middleware.awrap_model_call(request, handler)
    execute.assert_awaited_once()
    handler.assert_awaited_once()
    assert handler.await_args.args[0].messages == request.messages
    assert "_summarization_event" not in result.command.update
    assert result.command.update[COMPACTION_STATE_KEY].get("counter", "legacy") == "legacy"
