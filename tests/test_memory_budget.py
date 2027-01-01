"""Node budgets include the complete wire payload and protect room for follow-up reads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from ai_coding_harness.config import Settings
from ai_coding_harness.server.memory_budget import Evidence, NodeContext
from ai_coding_harness.server.memory_diagnostics import MemoryRuleError
from ai_coding_harness.server.memory_requests import _tokens, input_limit
from tests.test_memory_fallback import client, factory


def context(*materials, node="analysis", model=None, **options):
    settings = Settings(_env_file=None, **options)
    return NodeContext(model, settings, node, "JSON only", {"goal": "inspect"}, list(materials))


def test_configured_caps_reserve_output_and_choose_smaller_model():
    primary = client("primary", None, window=150000)
    backup = client("backup", None, window=79000)
    backup.max_tokens = 10000
    model = factory(primary, backup)()
    assert context(model=primary).limit == 96000
    assert context(model=model).limit == 69000
    assert context(model=model, node="draft").limit == 64000
    assert context().limit == 48000
    assert context(memory_analysis_input_tokens=1200).limit == 1200
    assert input_limit(primary) == 48000
    backup.max_tokens = 90000
    with pytest.raises(MemoryRuleError):
        context(model=model)
    with pytest.raises(ValidationError):
        context(memory_draft_initial_percent=100)


def test_initial_ranking_preserves_retrievable_paths_and_reserves_space():
    low = Evidence("low.py", "a" * 1000, "low")
    high = Evidence("high.py", "b" * 1000, "high", priority=10)
    ctx = context(low, high, memory_analysis_input_tokens=1500)
    assert ctx.tokens <= ctx.initial_limit < ctx.limit
    first, second = ctx.data["materials"]
    assert first["excerpt"] == high.text
    assert second == {"path": "low.py", "summary": "low"}
    assert ctx.deferred == ["low.py"]
    assert context(node="draft").initial_limit > context().initial_limit


def add_read(ctx, text):
    ctx.append_read(action={"action": "read_file", "path": "a.py"},
                    result={"text": text}, summary="important fact", paths=["a.py"])


async def test_compaction_keeps_evidence_and_matches_sent_messages():
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="{}")))
    ctx = context(model=model, memory_analysis_input_tokens=1600)
    add_read(ctx, "a" * 1500)
    add_read(ctx, "b" * 1500)
    first, last = ctx.data["history"]
    assert "result" not in first and first["summary"] == "important fact"
    assert first["source_paths"] == ["a.py"] and last["result"]["text"] == "b" * 1500
    assert await ctx.invoke() == "{}"
    assert _tokens(model.ainvoke.await_args.args[0]) == ctx.tokens <= ctx.limit


@pytest.mark.parametrize("options", [
    {"memory_read_rounds": 1}, {"memory_read_tokens": 450}, {"memory_analysis_input_tokens": 900},
])
def test_exhaustion_never_commits_a_partial_read(options):
    ctx = context(**options)
    add_read(ctx, "first")
    previous = ctx.read_tokens
    with pytest.raises(MemoryRuleError):
        add_read(ctx, "a" * 2000)
    assert ctx.read_tokens == previous and len(ctx.data["history"]) == 1
    assert ctx.data["history"][0]["result"] == {"text": "first"}


async def test_truncated_output_does_not_trigger_retry():
    reply = AIMessage(content="{}", response_metadata={"finish_reason": "length"})
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=reply))
    with pytest.raises(MemoryRuleError, match="截断"):
        await context(model=model).invoke()
    model.ainvoke.assert_awaited_once()
