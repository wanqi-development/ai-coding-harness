"""Shared per-model-call compaction rules for the three execution subagents."""

from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import HumanMessage

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.compaction_controller import (
    CompactionPolicy,
    ContextCompactionController,
)
from ai_coding_harness.agent.middleware.summarization import (
    COMPACTION_STATE_KEY,
    build_summarization,
)
from tests.test_summarization import (
    _backend,
    _long_history,
    _model,
    _ok_handler,
    _request,
    _settings,
    _tool_steps,
)

ROLES = ["coder", "planner", "reviewer"]


@pytest.mark.parametrize("usage,expected", [(0.6999, "deferred"), (0.7, "approved"), (0.86, "approved")])
def test_subagent_uses_one_threshold(usage, expected):
    result = ContextCompactionController(CompactionPolicy()).decide(
        {"usage_ratio": usage, "budget": 20_000, "candidate_cutoff": 2, "candidate_tokens": 8_000},
        turn_start=False, batch_complete=True, model_boundary=True,
    )
    assert result["decision"] == expected
    assert result["trigger"] == "model_call"


@pytest.mark.parametrize("role", ROLES)
async def test_each_model_boundary_can_compact_without_a_logical_run(role, monkeypatch):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings(), agent=role)
    summary = HumanMessage(content="working context")
    history = _long_history(4)
    event = {"cutoff_index": 3, "summary_message": summary, "file_path": "/archive"}
    execute = AsyncMock(return_value=([summary, history[-1]], event))
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    for _ in range(2):
        handler = AsyncMock(side_effect=_ok_handler)
        response = await middleware.awrap_model_call(
            _request(history, state={COMPACTION_STATE_KEY: {"checked_run_id": "same-run"}}), handler,
        )
        assert handler.await_args.args[0].messages == [summary, history[-1]]
        assert response.command.update["_summarization_event"] == event
    assert execute.await_count == 2


@pytest.mark.parametrize("role", ROLES)
async def test_subagent_skips_an_incomplete_batch_at_ordinary_pressure(role, monkeypatch):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings(), agent=role)
    execute = AsyncMock()
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    await middleware.awrap_model_call(_request([*_long_history(4), *_tool_steps(1)[:1]]), _ok_handler)
    execute.assert_not_awaited()


@pytest.mark.parametrize("role", ROLES)
async def test_failure_above_85_percent_keeps_history_if_still_within_input_budget(role, monkeypatch):
    middleware = build_summarization(_model(window=18_500), _backend(), _settings(), agent=role)
    history = _long_history(5)
    execute = AsyncMock(side_effect=RuntimeError("summary unavailable"))
    monkeypatch.setattr(middleware, "_execute_compaction", execute)
    handler = AsyncMock(side_effect=_ok_handler)
    await middleware.awrap_model_call(_request(history), handler)
    execute.assert_awaited_once()
    assert handler.await_args.args[0].messages == history


@pytest.mark.parametrize("role", ROLES)
async def test_input_budget_exhaustion_still_pauses_on_compaction_failure(role, monkeypatch):
    middleware = build_summarization(_model(window=10_000), _backend(), _settings(), agent=role)
    monkeypatch.setattr(middleware, "_execute_compaction", AsyncMock(side_effect=RuntimeError("failed")))
    handler = AsyncMock()
    with pytest.raises(TurnStop):
        await middleware.awrap_model_call(_request(_long_history(4)), handler)
    handler.assert_not_awaited()
