"""Progress isolation and atomic failure behavior for hierarchical compaction."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.summarization import build_summarization
from ai_coding_harness.agent.middleware.summary_input import SummaryInputs, summary_inputs
from ai_coding_harness.server.output_run_context import current_logical_run
from tests.test_summarization import _backend, _model, _ok_handler, _request, _settings, _tool_steps
from tests.test_summary_hierarchy import EvidenceModel, history, summarizer


async def test_progress_reports_actual_completion_separately_from_source_index():
    events = []
    model = EvidenceModel()
    await summarizer(model, audit=lambda stage, **fields: events.append((stage, fields))).summarize(history())
    assert events[0][0] == "summary_started"
    assert events[-1][0] == "summary_completed"
    assert len({fields["summary_id"] for _, fields in events}) == 1
    extracts = [f for stage, f in events if stage == "summary_chunk" and f["phase"] == "extract"]
    assert [f["completed_in_level"] for f in extracts] == list(range(1, len(extracts) + 1))
    assert extracts[0]["index"] != 1  # The first source request intentionally completes later.
    assert [f["index"] for f in extracts] != sorted(f["index"] for f in extracts)
    assert all(f["fragment_end"] > f["fragment_start"] for f in extracts)
    assert events[-1][1]["completed_calls"] == len(model.calls)
    assert events[-1][1]["started_calls"] == len(model.calls)
    assert all(metadata["summary_id"] == events[-1][1]["summary_id"] for _, _, metadata in model.calls)
    assert "EVIDENCE" not in json.dumps(events)


async def test_shared_summarizer_keeps_simultaneous_progress_and_old_context_isolated():
    events = []
    model = EvidenceModel()
    runner = summarizer(model, audit=lambda stage, **fields: events.append((stage, fields)))

    async def run(index):
        with summary_inputs(SummaryInputs(original_task=f"task{index}", previous_working_context=f"old{index}")):
            await runner.summarize(history())

    await asyncio.gather(run(1), run(2))
    completed = [f for stage, f in events if stage == "summary_completed"]
    assert len(completed) == len({f["summary_id"] for f in completed}) == 2
    for item in completed:
        calls = [(p, m) for _, p, m in model.calls if m["summary_id"] == item["summary_id"]]
        assert item["completed_calls"] == item["started_calls"] == len(calls)
        assert len({p["Original Task"] for p, _ in calls}) == 1
        contexts = [p["Previous Working Context"] for p, _ in calls if p["Previous Working Context"]]
        assert contexts in [["old1"], ["old2"]]


@pytest.mark.parametrize("phase", ["final", "merge"])
async def test_failed_merge_or_final_reports_generation_failure_without_completion(phase):
    events = []

    class FailedFinal(EvidenceModel):
        async def ainvoke(self, messages, **kwargs):
            if kwargs["config"]["metadata"]["summary_phase"] == phase:
                raise RuntimeError("sensitive provider details")
            return await super().ainvoke(messages, **kwargs)

    with pytest.raises(RuntimeError):
        await summarizer(FailedFinal(padding=700), audit=lambda stage, **fields: events.append((stage, fields))).summarize(history(30))
    assert events[-1][0] == "summary_failed"
    assert "summary_completed" not in [stage for stage, _ in events]
    incomplete = sum(stage in {"summary_call_failed", "summary_call_cancelled"} for stage, _ in events)
    assert events[-1][1]["started_calls"] == events[-1][1]["completed_calls"] + incomplete
    assert "sensitive provider details" not in json.dumps(events)


@pytest.mark.parametrize("role", ["main", "coder", "planner", "reviewer"])
@pytest.mark.parametrize("phase", ["extract", "final"])
async def test_partial_generation_failure_keeps_raw_history_and_does_not_archive(role, phase, monkeypatch):
    class FailedSummary(EvidenceModel):
        attempted = False

        async def ainvoke(self, messages, **kwargs):
            if kwargs["config"]["metadata"]["summary_phase"] == phase:
                self.attempted = True
                raise RuntimeError("fixture failure")
            return await super().ainvoke(messages, **kwargs)

    middleware = build_summarization(
        _model(window=35_000), _backend(), _settings(context_summary_input_tokens=8000), agent=role,
    )
    middleware._lc_helper._summary_model = FailedSummary()
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, ms: (ms, 0)))
    archive = AsyncMock(return_value="/conversation_history/test.md")
    monkeypatch.setattr(middleware, "_aoffload_to_backend", archive)
    raw = [HumanMessage(content="Do not change other requirements"), *_tool_steps(9)]
    before = [message.model_dump() for message in raw]
    handler = AsyncMock(side_effect=_ok_handler)
    token = current_logical_run.set("hierarchy-failure-test")
    try:
        result = await middleware.awrap_model_call(_request(raw), handler)
    finally:
        current_logical_run.reset(token)
    archive.assert_not_awaited()
    assert middleware._lc_helper._summary_model.attempted
    assert "_summarization_event" not in result.command.update
    assert handler.await_args.args[0].messages == raw
    assert [message.model_dump() for message in raw] == before


@pytest.mark.parametrize("role", ["main", "coder", "planner", "reviewer"])
async def test_forced_compaction_failure_pauses_without_replacing_history(role, monkeypatch):
    class FailedModel:
        attempted = False

        async def ainvoke(self, messages, **kwargs):
            self.attempted = True
            raise RuntimeError("fixture failure")

    middleware = build_summarization(
        _model(window=35_000), _backend(), _settings(context_summary_input_tokens=8000), agent=role,
    )
    middleware._lc_helper._summary_model = FailedModel()
    monkeypatch.setattr(middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, ms: (ms, 0)))
    archive = AsyncMock()
    monkeypatch.setattr(middleware, "_aoffload_to_backend", archive)
    raw = [HumanMessage(content="preserve task"), *_tool_steps(18)]
    request = _request(raw)
    handler = AsyncMock(side_effect=_ok_handler)
    with pytest.raises(TurnStop) as error:
        await middleware.awrap_model_call(request, handler)
    assert middleware._lc_helper._summary_model.attempted
    assert error.value.extra["compaction_failure"] == "compaction_failed"
    assert request.state["messages"] == raw
    assert "_summarization_event" not in request.state
    handler.assert_not_awaited()
    archive.assert_not_awaited()


async def test_many_fragments_do_not_create_unbounded_background_tasks(monkeypatch):
    created = []
    create_task = asyncio.create_task

    def tracked_create_task(coro):
        task = create_task(coro)
        created.append(task)
        assert sum(not t.done() for t in created) <= 2
        return task

    monkeypatch.setattr(asyncio, "create_task", tracked_create_task)
    model = EvidenceModel()
    await summarizer(model).summarize(history(60))
    assert len(model.calls) > 20
    assert all(task.done() for task in created)


async def test_immediate_failure_stops_queued_fragments_before_they_start():
    class FailedModel:
        calls = 0

        async def ainvoke(self, messages, **kwargs):
            self.calls += 1
            raise RuntimeError("immediate failure")

    model = FailedModel()
    with pytest.raises(RuntimeError):
        await summarizer(model, concurrency=3).summarize(history(30))
    assert model.calls == 1


async def test_planning_and_review_evidence_reaches_final_in_source_order():
    class KeepEvidenceModel:
        def __init__(self):
            self.calls = []

        async def ainvoke(self, messages, **kwargs):
            payload = json.loads(messages[1].text)
            self.calls.append(payload)
            # Transport test only. Semantic correctness requires real-model evaluation.
            evidence = payload["Source Fragment"] or json.dumps(payload["Partial Summaries"], ensure_ascii=False)
            markers = [marker for marker in ("STEP_DRAFT", "OPEN_FINDING", "NOT_ACCEPTED") if marker in evidence]
            return AIMessage(content=" ".join(markers) or "no new marker")

    model = KeepEvidenceModel()
    with summary_inputs(SummaryInputs(previous_working_context="OLD_DECISION")):
        await summarizer(model).summarize([
            HumanMessage(content="STEP_DRAFT goal=required write_scope=src depends_on=s1 done_criteria=tests"),
            AIMessage(content="x" * 6000),
            HumanMessage(content="OPEN_FINDING severity=P2 file=src/a.py status=Confirmed"),
            AIMessage(content="x" * 6000),
            HumanMessage(content="NOT_ACCEPTED subagent returned, main acceptance pending"),
            AIMessage(content="x" * 6000),
        ])
    final = model.calls[-1]
    ordered = " ".join(n["summary"] for n in final["Partial Summaries"])
    assert ordered.index("STEP_DRAFT") < ordered.index("OPEN_FINDING") < ordered.index("NOT_ACCEPTED")
    assert final["Previous Working Context"] == "OLD_DECISION"
