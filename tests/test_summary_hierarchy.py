"""Hierarchical orchestration using deterministic model responses, without network."""

import asyncio
import json
import re
from itertools import pairwise

import pytest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from ai_coding_harness.agent.middleware.summarization import build_summarization
from ai_coding_harness.agent.middleware.summary_input import (
    SummaryInputs,
    WorkingContextSummarizer,
    summary_inputs,
)
from tests.test_summarization import _backend, _model, _settings


class EvidenceModel:
    def __init__(self, *, padding=0, overflow_phase=None):
        self.calls = []
        self.active = self.peak = 0
        self.padding = padding
        self.overflow_phase = overflow_phase
        self.completed = []

    async def ainvoke(self, messages, **kwargs):
        payload = json.loads(messages[1].text)
        metadata = kwargs["config"]["metadata"]
        self.calls.append((messages, payload, metadata))
        if metadata["summary_phase"] == self.overflow_phase:
            self.overflow_phase = None
            raise ContextOverflowError("fixture overflow")
        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            # Complete siblings out of order deliberately.
            await asyncio.sleep(0.002 if payload["fragment_start"] == 0 else 0)
            evidence = " ".join([
                payload["Source Fragment"], payload["Previous Working Context"],
                *(n["summary"] for n in payload["Partial Summaries"]),
            ])
            markers = sorted(set(re.findall(r"EVIDENCE_\d+", evidence)))
            self.completed.append(payload["fragment_start"])
            return AIMessage(content="Working Context " + " ".join(markers) + "x" * self.padding)
        finally:
            self.active -= 1


def summarizer(model, *, limit=4000, concurrency=2, audit=None):
    return WorkingContextSummarizer(
        model=model, prompt="FINAL_ROLE_PROMPT", counter=lambda ms: sum(len(m.text) for m in ms),
        input_limit=limit, output_tokens=2048, concurrency=concurrency, audit=audit,
    )


def history(count=10):
    result = []
    for i in range(count):
        result.extend([HumanMessage(content=f"task EVIDENCE_{i} " + "x" * 1000), AIMessage(content="answer")])
    return result


@pytest.mark.parametrize("concurrency", [1, 2, 3])
async def test_independent_extraction_is_bounded_and_final_input_order_is_stable(concurrency):
    model = EvidenceModel()
    with summary_inputs(SummaryInputs(original_task="constraints", previous_working_context="EVIDENCE_99")):
        result = await summarizer(model, concurrency=concurrency).summarize(history())
    assert model.peak == concurrency
    assert all(f"EVIDENCE_{i}" in result for i in [*range(10), 99])
    extracts = [p for _, p, m in model.calls if m["summary_phase"] == "extract"]
    assert len(extracts) > 1
    assert all(not p["Previous Working Context"] and not p["Partial Summaries"] for p in extracts)
    assert all("FINAL_ROLE_PROMPT" not in ms[0].text for ms, _, m in model.calls if m["summary_phase"] != "final")
    final_messages, final, metadata = model.calls[-1]
    assert metadata["summary_phase"] == "final"
    assert "FINAL_ROLE_PROMPT" in final_messages[0].text
    assert final["Previous Working Context"] == "EVIDENCE_99"
    ranges = [(n["source_start"], n["source_end"]) for n in final["Partial Summaries"]]
    assert ranges == sorted(ranges)
    assert all(left[1] == right[0] for left, right in pairwise(ranges))
    assert all(sum(len(m.text) for m in ms) <= 4000 for ms, _, _ in model.calls)


async def test_multiple_merge_layers_preserve_evidence_and_do_not_chain_siblings():
    model = EvidenceModel(padding=700)
    result = await summarizer(model).summarize(history(30))
    assert all(f"EVIDENCE_{i}" in result for i in range(30))
    merges = [(p, m) for _, p, m in model.calls if m["summary_phase"] == "merge"]
    assert len({m["summary_level"] for _, m in merges}) >= 2
    assert all(not p["Previous Working Context"] for p, _ in merges)
    assert model.calls[-1][2]["summary_level"] >= 3


async def test_single_fragment_directly_uses_final_role_prompt_once():
    model = EvidenceModel()
    result = await summarizer(model).summarize([HumanMessage(content="EVIDENCE_1"), AIMessage(content="done")])
    assert "EVIDENCE_1" in result
    assert len(model.calls) == 1
    assert model.calls[0][2]["summary_phase"] == "final"


@pytest.mark.parametrize("phase", ["extract", "final"])
async def test_provider_overflow_recovery_keeps_all_evidence(phase):
    model = EvidenceModel(overflow_phase=phase)
    result = await summarizer(model).summarize(history())
    assert all(f"EVIDENCE_{i}" in result for i in range(10))
    assert model.active == 0


async def test_single_direct_provider_overflow_falls_back_to_extract_then_final():
    model = EvidenceModel(overflow_phase="final")
    result = await summarizer(model).summarize([AIMessage(content="EVIDENCE_1")])
    assert "EVIDENCE_1" in result
    assert [m["summary_phase"] for _, _, m in model.calls] == ["final", "extract", "final"]


async def test_failed_sibling_cancels_inflight_requests_and_skips_final():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class FailedModel:
        async def ainvoke(self, messages, **kwargs):
            assert kwargs["config"]["metadata"]["summary_phase"] == "extract"
            if json.loads(messages[1].text)["fragment_start"] == 0:
                await started.wait()
                raise RuntimeError("fixture failure")
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    with pytest.raises(RuntimeError, match="fixture failure"):
        await summarizer(FailedModel()).summarize(history())
    assert cancelled.is_set()


async def test_cancellation_waits_for_all_child_requests_to_stop():
    started = asyncio.Event()
    active = 0

    class BlockingModel:
        async def ainvoke(self, messages, **kwargs):
            nonlocal active
            active += 1
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                active -= 1

    task = asyncio.create_task(summarizer(BlockingModel()).summarize(history()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert active == 0


async def test_nonshrinking_summaries_fail_instead_of_looping():
    model = EvidenceModel(padding=3000)
    with pytest.raises(ValueError, match="progress|budget"):
        await summarizer(model).summarize(history())
    assert len(model.calls) < 20


async def test_maximum_layer_guard_bounds_total_work():
    model = EvidenceModel(padding=700)
    tree = summarizer(model)
    tree.tree.MAX_LEVELS = 1
    with pytest.raises(ValueError, match="maximum number of levels"):
        await tree.summarize(history(30))


async def test_oversized_tool_record_is_continuous_and_tagged_with_call_identity():
    model = EvidenceModel()
    tool_text = "EVIDENCE_1" + "x" * 20000 + "EVIDENCE_2"
    await summarizer(model).summarize([
        AIMessage(content="", tool_calls=[{"id": "call", "name": "execute", "args": {}}]),
        ToolMessage(content=tool_text, tool_call_id="call", name="execute"),
    ])
    parts = sorted((p for _, p, m in model.calls if m["summary_phase"] == "extract"), key=lambda p: p["fragment_start"])
    records = [json.loads(line) for line in "".join(p["Source Fragment"] for p in parts).splitlines()]
    assert records[1]["content"] == tool_text
    continuations = [p["Fragment Context"] for p in parts if p["Fragment Context"]["starts_inside_record"]]
    assert continuations
    assert all(c["tool_calls"] == [{"id": "call", "name": "execute"}] for c in continuations)


@pytest.mark.parametrize("role", ["main", "coder", "planner", "reviewer"])
async def test_all_role_templates_only_apply_to_final_working_context(role):
    model = EvidenceModel()
    middleware = build_summarization(_model(window=260_000), _backend(), _settings(), agent=role)
    middleware._lc_helper._summary_model = model
    await middleware._acreate_summary(history(200))
    assert len(model.calls) > 2
    assert all("局部执行证据压缩" in ms[0].text for ms, _, m in model.calls if m["summary_phase"] == "extract")
    final_system = model.calls[-1][0][0].text
    assert "Working Context" in final_system
    assert middleware._lc_helper.summary_prompt in final_system


@pytest.mark.parametrize("value", [0, -1, 17])
def test_concurrency_settings_reject_invalid_values(value):
    with pytest.raises(ValidationError):
        _settings(context_summary_concurrency=value)


def test_concurrency_setting_reaches_runtime():
    middleware = build_summarization(_model(), _backend(), _settings(context_summary_concurrency=3))
    assert middleware._summary_concurrency == 3
