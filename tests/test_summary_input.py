"""Real summary-input construction, hierarchical merging and failure protection."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.tools import tool
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, interrupt
from sqlalchemy.exc import SQLAlchemyError

from ai_coding_harness.agent.middleware import summary_context
from ai_coding_harness.agent.middleware.summarization import build_summarization
from ai_coding_harness.agent.middleware.summary_input import (
    SummaryInputs,
    WorkingContextSummarizer,
    sanitize,
    summary_inputs,
)
from ai_coding_harness.db.models import (
    Plan,
    PlanStep,
    Review,
    ReviewFinding,
    WorkTask,
    WorkTaskRepository,
)
from ai_coding_harness.session.task_context import TaskContext
from tests.test_summarization import (
    _backend,
    _model,
    _ok_handler,
    _OpenAiFake,
    _request,
    _settings,
    _tool_steps,
)


class RecordingSummaryModel:
    def __init__(self, *, response=None, fail_once=False):
        self.calls = []
        self.response = response
        self.fail_once = fail_once

    async def ainvoke(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.fail_once and len(self.calls) == 1:
            raise ContextOverflowError("fixture overflow")
        if self.response is not None:
            return self.response
        await asyncio.sleep(0)
        return AIMessage(content=f"Working Context {len(self.calls)}")


def _summarizer(model, *, limit=4500):
    return WorkingContextSummarizer(
        model=model, prompt="Rebuild the working context", counter=lambda ms: sum(len(m.text) for m in ms),
        input_limit=limit, output_tokens=500,
    )


def _payloads(model):
    return [json.loads(messages[1].text) for messages, _ in model.calls]


def _joined_source(model):
    payloads = sorted((p for p in _payloads(model) if p["Source Fragment"]), key=lambda p: p["fragment_start"])
    position = 0
    for payload in payloads:
        assert payload["fragment_start"] == position
        position = payload["fragment_end"]
    return "".join(p["Source Fragment"] for p in payloads)


@pytest.mark.parametrize("role", ["coder", "planner", "reviewer"])
async def test_all_roles_summarize_long_tool_only_suffixes_without_dropping_history(role):
    model = RecordingSummaryModel()
    middleware = build_summarization(_model(window=260_000), _backend(), _settings(), agent=role)
    middleware._lc_helper._summary_model = model
    history = [HumanMessage(content="Original delegated task"), *_tool_steps(80)]
    history[2].content += " FIRST_EVIDENCE"
    history[80].content += " MIDDLE_EVIDENCE"
    history[-1].content += " LAST_EVIDENCE"

    result = await middleware._acreate_summary(history)

    assert result.startswith("Working Context")
    assert len(model.calls) > 1
    source = _joined_source(model)
    for marker in ["FIRST_EVIDENCE", "MIDDLE_EVIDENCE", "LAST_EVIDENCE"]:
        assert marker in source
    assert source.count('"source": "Execution History"') == len(history)
    for messages, kwargs in model.calls:
        assert middleware.token_counter(messages) <= 40_000
        assert kwargs["config"]["metadata"]["lc_source"] == "summarization"
        assert kwargs["max_tokens"] == 8192
    payloads = _payloads(model)
    assert all(not p["Previous Working Context"] for p in payloads)
    assert all(p["output_kind"] == "partial_evidence" for p in payloads[:-1])
    assert payloads[-1]["output_kind"] == "working_context"
    assert len(payloads[-1]["Partial Summaries"]) == len(payloads) - 1


async def test_no_human_and_oversized_single_tool_result_are_processed_completely():
    model = RecordingSummaryModel()
    text = "FIRST" + "long log " * 3000 + "LAST"
    await _summarizer(model).summarize([ToolMessage(content=text, tool_call_id="call")])
    source = _joined_source(model)
    assert len(model.calls) > 2
    assert json.loads(source)["content"] == text
    assert all(sum(len(m.text) for m in ms) <= 4500 for ms, _ in model.calls)


async def test_previous_context_is_merged_once_with_all_new_evidence():
    model = RecordingSummaryModel()
    inputs = SummaryInputs(
        original_task="Keep the original constraints", previous_working_context="PREVIOUS_STATE",
        records=[{"source": "Persistence Snapshot", "record_type": "plan", "value": {"id": 84}}],
    )
    old_wrapper = HumanMessage(content="do not repeat archive wrapper", additional_kwargs={"lc_source": "summarization"})
    with summary_inputs(inputs):
        await _summarizer(model).summarize([old_wrapper, AIMessage(content="new finding " * 1000)])
    first = _payloads(model)[0]
    assert first["Original Task"] == inputs.original_task
    assert not first["Previous Working Context"]
    assert _payloads(model)[-1]["Previous Working Context"] == "PREVIOUS_STATE"
    assert '"id": 84' in _joined_source(model)
    assert "do not repeat archive wrapper" not in _joined_source(model)


async def test_concurrent_summaries_keep_tasks_and_previous_context_isolated():
    async def run(name):
        model = RecordingSummaryModel()
        with summary_inputs(SummaryInputs(original_task=name, previous_working_context=name + " old")):
            await _summarizer(model).summarize([AIMessage(content=name * 2000)])
        assert all(p["Original Task"] == name for p in _payloads(model))
        assert _payloads(model)[-1]["Previous Working Context"] == name + " old"

    await asyncio.gather(run("coder"), run("planner"), run("reviewer"))


async def test_provider_overflow_retries_same_source_prefix_with_smaller_fragment():
    model = RecordingSummaryModel(fail_once=True)
    await _summarizer(model).summarize([AIMessage(content="x" * 10000)])
    payloads = _payloads(model)
    assert payloads[0]["fragment_start"] == payloads[1]["fragment_start"] == 0
    assert payloads[1]["fragment_end"] < payloads[0]["fragment_end"]
    model.calls.pop(0)  # The rejected request produced no summary.
    assert json.loads(_joined_source(model))["content"] == "x" * 10000


@pytest.mark.parametrize("response", [
    AIMessage(content=""),
    AIMessage(content="Previous conversation was too long to summarize."),
    AIMessage(content="No previous conversation history."),
    AIMessage(content="partial", response_metadata={"finish_reason": "length"}),
    AIMessage(content="partial", response_metadata={"stop_reason": "max_tokens"}),
    AIMessage(content="partial", response_metadata={"status": "incomplete"}),
])
async def test_unusable_summary_never_replaces_history(response):
    with pytest.raises(ValueError, match="unusable"):
        await _summarizer(RecordingSummaryModel(response=response)).summarize([AIMessage(content="source")])


async def test_prompt_and_previous_context_alone_exceed_budget_without_calling_model():
    model = RecordingSummaryModel()
    with (
        summary_inputs(SummaryInputs(previous_working_context="x" * 5000)),
        pytest.raises(ValueError, match="no source input budget"),
    ):
        await _summarizer(model, limit=1000).summarize([AIMessage(content="new")])
    assert not model.calls


async def test_redaction_precedes_json_escaping_and_fragmentation(monkeypatch):
    secret = 'private-"value\\and\nnewline'
    monkeypatch.setattr("ai_coding_harness.agent.middleware.summary_input.get_redact_terms", lambda: (secret,))
    model = RecordingSummaryModel()
    history = [
        HumanMessage(content=secret),
        AIMessage(content="", tool_calls=[{"name": "recordPlanStep", "id": "c", "args": {"execution_token": "short"}}]),
        ToolMessage(content=json.dumps({"execution_token": "execution-secret", "evidence": secret}), tool_call_id="c"),
    ]
    await _summarizer(model).summarize(history)
    outbound = "\n".join(m.text for ms, _ in model.calls for m in ms)
    assert secret not in outbound
    assert "execution-secret" not in outbound
    assert '"short"' not in outbound
    assert "已脱敏" in outbound
    assert sanitize({"nested": {"API-KEY": "value"}})["nested"]["API-KEY"] == "[已脱敏]"


@pytest.mark.parametrize("role", ["coder", "planner", "reviewer"])
async def test_real_middleware_archives_and_inherits_context_on_second_compaction(role, monkeypatch):
    model = RecordingSummaryModel()
    middleware = build_summarization(_model(window=35_000), _backend(), _settings(), agent=role)
    middleware._lc_helper._summary_model = model
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, ms: (ms, 0)))
    archive = AsyncMock(return_value="/conversation_history/test.md")
    monkeypatch.setattr(middleware, "_aoffload_to_backend", archive)
    history = [HumanMessage(content="Original task, do not alter other changes"), *_tool_steps(18)]
    handler = AsyncMock(side_effect=_ok_handler)
    first = await middleware.awrap_model_call(_request(history), handler)
    event = first.command.update["_summarization_event"]
    assert event["original_task"] == history[0].text
    assert event["working_context"].startswith("Working Context")
    assert "Original task, do not alter other changes" in event["summary_message"].text
    first_calls = len(model.calls)
    expanded = [*history, *_tool_steps(18)]
    await middleware.awrap_model_call(_request(expanded, state=first.command.update), handler)
    assert len(model.calls) > first_calls
    assert _payloads(model)[-1]["Previous Working Context"] == event["working_context"]
    assert archive.await_count == 2
    assert history[0].text == "Original task, do not alter other changes"


@pytest.mark.parametrize("role", ["coder", "planner", "reviewer"])
async def test_archive_failure_keeps_original_messages_and_checkpoint(role, monkeypatch):
    middleware = build_summarization(_model(window=35_000), _backend(), _settings(), agent=role)
    middleware._lc_helper._summary_model = RecordingSummaryModel()
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, ms: (ms, 0)))
    monkeypatch.setattr(middleware, "_aoffload_to_backend", AsyncMock(return_value=None))
    history = [HumanMessage(content="task"), *_tool_steps(10)]
    handler = AsyncMock(side_effect=_ok_handler)
    result = await middleware.awrap_model_call(_request(history), handler)
    assert handler.await_args.args[0].messages == history
    assert "_summarization_event" not in result.command.update


def _turn(task=None):
    return SimpleNamespace(
        session=SimpleNamespace(db_id=1), task=task,
        request=SimpleNamespace(message="CURRENT_REQUEST"),
        plan=SimpleNamespace(plan_id=None),
        target_scope=SimpleNamespace(plan_id=None, review_id=None, model_dump=lambda **_: {}),
    )


async def test_main_uses_current_request_instead_of_first_historical_topic(monkeypatch):
    monkeypatch.setattr(summary_context, "current_turn", lambda: _turn())
    inputs = await summary_context.load_summary_inputs(_request([HumanMessage(content="OLD_TOPIC")]), agent="main")
    assert inputs.original_task == "CURRENT_REQUEST"


async def test_old_event_context_and_delegated_task_remain_available_without_database():
    summary = HumanMessage(content="old archive summary", additional_kwargs={"lc_source": "summarization"})
    inputs = await summary_context.load_summary_inputs(_request([
        HumanMessage(content="delegation"), AIMessage(content="done")
    ], state={"_summarization_event": {"summary_message": summary}}), agent="coder")
    assert inputs.original_task == "delegation"
    assert inputs.previous_working_context == "old archive summary"
    assert inputs.records[-1]["availability"] == "unavailable"


class SnapshotDatabase:
    def __init__(self, *, review=None, findings=(), fail=False):
        self.review, self.findings, self.fail = review, findings, fail
        self.queries = []
        self.open = False

    @asynccontextmanager
    async def session(self):
        if self.fail:
            raise SQLAlchemyError("database unavailable")
        self.open = True
        try:
            yield self
        finally:
            self.open = False

    async def scalar(self, query):
        self.queries.append(query)
        return self.review

    async def scalars(self, query):
        self.queries.append(query)
        return self.findings


@pytest.mark.parametrize("role", ["main", "coder", "planner", "reviewer"])
async def test_explicit_persistence_references_are_session_scoped_and_use_actual_fields(role, monkeypatch):
    stamp = datetime(2026, 12, 24, tzinfo=UTC)
    task = TaskContext(session_id=1, session_repo_id=2, repo_dir="/repo", task_id=18, plan_id=84, review_id=9)
    turn = _turn(task)
    monkeypatch.setattr(summary_context, "current_turn", lambda: turn)
    get_task = AsyncMock(return_value=WorkTaskRepository(
        task=WorkTask(id=18, status="active", plan_id=84), task_id=18, session_repo_id=2, branch="feature/docs",
    ))
    get_plan = AsyncMock(return_value=Plan(id=84, status="executing", updated_at=stamp))
    steps = AsyncMock(return_value=[PlanStep(plan_id=84, step_id="s1", status="running", evidence={"checks": [{"command": "pytest"}]})])
    monkeypatch.setattr(summary_context, "get_task_repository", get_task)
    monkeypatch.setattr(summary_context, "get_plan", get_plan)
    monkeypatch.setattr(summary_context, "list_plan_steps", steps)
    db = SnapshotDatabase(review=Review(id=9, session_id=1), findings=[ReviewFinding(id=7, review_id=9, status="open")])
    inputs = await summary_context.load_summary_inputs(_request([HumanMessage(content="task")]), agent=role, database=db)
    assert not db.open
    assert not any(r.get("availability") == "unavailable" for r in inputs.records)
    get_task.assert_awaited_once_with(db, session=turn.session, task_id=18, session_repo_id=2)
    get_plan.assert_awaited_once_with(db, session_id=1, plan_id=84)
    types = {r.get("record_type") for r in inputs.records}
    assert {"work_task", "plan", "review", "review_finding"} <= types
    assert next(r for r in inputs.records if r.get("record_type") == "work_task")["value"]["branch"] == "feature/docs"
    assert ("plan_step" in types) == (role != "main")
    assert "reviews.session_id" in str(db.queries[0])
    assert db.queries[0].compile().params["session_id_1"] == 1
    assert next(r for r in inputs.records if r.get("record_type") == "plan")["value"]["version"] == stamp.isoformat()


async def test_missing_plan_does_not_query_steps_or_guess_latest_plan(monkeypatch):
    turn = _turn(TaskContext(session_id=1, session_repo_id=2, repo_dir="/repo", plan_id=84))
    monkeypatch.setattr(summary_context, "current_turn", lambda: turn)
    monkeypatch.setattr(summary_context, "get_plan", AsyncMock(return_value=None))
    steps = AsyncMock()
    monkeypatch.setattr(summary_context, "list_plan_steps", steps)
    inputs = await summary_context.load_summary_inputs(_request([HumanMessage(content="task")]), agent="coder", database=SnapshotDatabase())
    steps.assert_not_awaited()
    assert next(r for r in inputs.records if r.get("record_type") == "plan")["value"] is None


async def test_database_failure_marks_unavailable_and_keeps_original_task(monkeypatch):
    monkeypatch.setattr(summary_context, "current_turn", lambda: _turn())
    inputs = await summary_context.load_summary_inputs(_request([HumanMessage(content="delegation")]), agent="coder", database=SnapshotDatabase(fail=True))
    assert inputs.original_task == "delegation"
    assert inputs.records[-1]["availability"] == "unavailable"
    assert inputs.records[-1]["error_type"] == "SQLAlchemyError"


@pytest.mark.parametrize("role", ["coder", "planner", "reviewer"])
async def test_checkpoint_resume_keeps_original_history_and_compacts_after_tool_result(role, monkeypatch):
    class ScriptedModel(_OpenAiFake):
        def bind_tools(self, tools, **kwargs):
            return self

    @tool
    async def checkpoint_gate() -> str:
        """Return a large result after the interrupted execution is resumed."""
        interrupt({"kind": "approval"})
        return "NEW_EVIDENCE " + "甲" * 30000

    @tool
    async def checkpoint_marker() -> str:
        """Record a small follow-up check after the large tool result."""
        return "follow-up verified"

    model = ScriptedModel(messages=iter([
        AIMessage(content="", tool_calls=[{"id": "gate", "name": "checkpoint_gate", "args": {}}]),
        AIMessage(content="", tool_calls=[{"id": "marker", "name": "checkpoint_marker", "args": {}}]),
        AIMessage(content="finished after resume"),
    ]))
    model.profile = {"max_input_tokens": 35000}
    summary_model = RecordingSummaryModel()
    middleware = build_summarization(model, _backend(), _settings(), agent=role)
    middleware._lc_helper._summary_model = summary_model
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, ms: (ms, 0)))
    archive = AsyncMock(return_value="/conversation_history/checkpoint.md")
    monkeypatch.setattr(middleware, "_aoffload_to_backend", archive)
    graph = create_agent(model, tools=[checkpoint_gate, checkpoint_marker], middleware=[middleware], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": role}}
    history = [HumanMessage(id="original", content="Preserve delegated constraints"), *_tool_steps(10)]
    await graph.ainvoke({"messages": history}, config)
    before = (await graph.aget_state(config)).values
    assert before["messages"][0].id == "original"
    event = before["_summarization_event"]
    assert event["original_task"] == "Preserve delegated constraints"
    assert event["working_context"].startswith("Working Context")
    first_calls = len(summary_model.calls)
    result = await graph.ainvoke(Command(resume=True), config)
    restored = (await graph.aget_state(config)).values
    assert result["messages"][-1].text == "finished after resume"
    assert restored["messages"][0].id == "original"
    assert restored["_summarization_event"]["cutoff_index"] > event["cutoff_index"]
    assert _payloads(summary_model)[-1]["Previous Working Context"] == event["working_context"]
    assert archive.await_count == 2
    assert "NEW_EVIDENCE" in "".join(p["Source Fragment"] for p in _payloads(summary_model)[first_calls:])


async def test_summary_generation_cap_is_independent_of_savings_estimate():
    model = RecordingSummaryModel()
    settings = _settings(context_summary_output_tokens=4567, context_compaction_policies='{"default":{"summary_tokens":1234}}')
    middleware = build_summarization(_model(), _backend(), settings, agent="coder")
    middleware._lc_helper._summary_model = model
    await middleware._acreate_summary([HumanMessage(content="task"), AIMessage(content="result")])
    assert middleware._controller.policy.summary_tokens == 1234
    assert model.calls[0][1]["max_tokens"] == 4567


async def test_summary_input_limit_counts_prompt_task_previous_context_and_output_reserve():
    model = RecordingSummaryModel()
    settings = _settings(context_summary_input_tokens=40_000, context_summary_output_tokens=6000)
    middleware = build_summarization(_model(window=15_000), _backend(), settings, agent="coder")
    middleware._lc_helper._summary_model = model
    with summary_inputs(SummaryInputs(original_task="task", previous_working_context="old context")):
        await middleware._acreate_summary([AIMessage(content="甲" * 30000)])
    limit = 15000 - 6000 - 1024
    assert len(model.calls) > 1
    assert all(middleware.token_counter(ms) <= limit for ms, _ in model.calls)


async def test_empty_history_does_not_call_summary_model():
    model = RecordingSummaryModel()
    with pytest.raises(ValueError, match="No history"):
        await _summarizer(model).summarize([])
    assert not model.calls
