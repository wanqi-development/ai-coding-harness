import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ai_coding_harness.agent.middleware.compaction_boundary import completed_step_boundaries
from ai_coding_harness.agent.middleware.summarization import build_summarization
from tests.test_summarization import (
    _backend,
    _long_history,
    _model,
    _ok_handler,
    _request,
    _settings,
)
from tests.test_summary_input import RecordingSummaryModel


def _done_batch(*, status="done", result=None, parallel=False):
    calls = [{"id": "step", "name": "recordPlanStep", "args": {"plan_id": 84, "step_id": "s1", "status": status}}]
    if parallel:
        calls.append({"id": "other", "name": "execute", "args": {}})
    return [
        AIMessage(content="", tool_calls=calls),
        ToolMessage(name="recordPlanStep", tool_call_id="step", content=json.dumps(
            result if result is not None else {"plan_id": 84, "step_id": "s1", "status": status, "plan_status": "executing"}
        )),
    ]


@pytest.mark.parametrize("status", ["running", "failed", "resume"])
def test_only_a_completed_step_is_a_boundary(status):
    assert completed_step_boundaries(_done_batch(status=status)) == []


@pytest.mark.parametrize("result", [
    {"error": "failed"},
    {"plan_id": 85, "step_id": "s1", "status": "done", "plan_status": "executing"},
    {"plan_id": 84, "step_id": "s2", "status": "done", "plan_status": "executing"},
    {"plan_id": 84, "step_id": "s1", "status": "done"},
    "done",
])
def test_failed_or_mismatched_result_cannot_be_used(result):
    assert completed_step_boundaries(_done_batch(result=result)) == []


def test_boundary_waits_for_all_parallel_tool_results():
    messages = _done_batch(parallel=True)
    assert completed_step_boundaries(messages) == []
    messages.append(ToolMessage(content="finished", tool_call_id="other"))
    assert completed_step_boundaries(messages) == [3]


def test_non_json_and_tool_error_results_are_not_boundaries():
    messages = _done_batch()
    messages[-1].content = "done"
    assert completed_step_boundaries(messages) == []
    messages = _done_batch()
    messages[-1].status = "error"
    assert completed_step_boundaries(messages) == []


def test_coder_retains_in_progress_step_after_latest_usable_completed_step():
    middleware = build_summarization(_model(window=35000), _backend(), _settings(), agent="coder")
    before = _long_history(4)
    history = [*before, *_done_batch(), *_long_history(4)]
    cutoff, _ = middleware._candidate(history, None, budget=30000)
    assert cutoff == len(before) + 2
    assert middleware.token_counter(history[cutoff:]) > 30000 // 4


@pytest.mark.parametrize("role", ["planner", "reviewer"])
def test_other_roles_retain_their_default_policy_even_if_history_mentions_record_plan_step(role):
    history = [*_long_history(4), *_done_batch(), *_long_history(4)]
    middleware = build_summarization(_model(window=35000), _backend(), _settings(), agent=role)
    cutoff, _ = middleware._candidate(history, None, budget=30000)
    assert cutoff > 6


def test_unusable_old_step_falls_back_to_quarter_retention():
    middleware = build_summarization(_model(window=35000), _backend(), _settings(), agent="coder")
    history = [HumanMessage(content="task"), *_done_batch(), *_long_history(8)]
    cutoff, _ = middleware._candidate(history, None, budget=30000)
    assert cutoff > 3


async def test_last_completed_step_can_compact_to_working_context_without_orphan_tool_result(monkeypatch):
    middleware = build_summarization(_model(window=18500), _backend(), _settings(), agent="coder")
    middleware._lc_helper._summary_model = RecordingSummaryModel()
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, ms: (ms, 0)))
    monkeypatch.setattr(middleware, "_aoffload_to_backend", AsyncMock(return_value="/history/completed.md"))
    history = [*_long_history(4), *_done_batch()]
    handler = AsyncMock(side_effect=_ok_handler)
    response = await middleware.awrap_model_call(_request(history), handler)
    event = response.command.update["_summarization_event"]
    assert event["cutoff_index"] == len(history)
    assert handler.await_args.args[0].messages == [event["summary_message"]]
    assert history[-1].tool_call_id == "step"
