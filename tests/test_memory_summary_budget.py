"""Intermediate summaries are limited by the next serialized request, not a character quota."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from ai_coding_harness.server.memory_diagnostics import MemoryRuleError
from ai_coding_harness.server.memory_draft import Document, generate_documents
from ai_coding_harness.server.memory_overview import Evidence, fit_summaries
from ai_coding_harness.server.memory_requests import _tokens, input_limit
from tests.test_memory_groups import group_docs, outline, snapshot
from tests.test_memory_initialization import reply


@pytest.mark.parametrize("over_budget", [False, True])
async def test_sixth_evidence_and_engineering_summary_follow_each_request_budget(over_budget, caplog):
    caplog.set_level("INFO", logger="ai_coding_harness.server.memory_overview")
    long = '长摘要🙂"\n' * (2000 if over_budget else 90) + "结束"
    summaries = []
    groups = set()
    seen_outline = False

    def check_summary(value):
        if over_budget:
            assert value.endswith("…") and long.startswith(value[:-1])
            assert 480 < len(value) < len(long)
        else:
            assert value == long and len(value) > 480

    async def generate(messages, config):
        nonlocal seen_outline
        assert _tokens(messages) <= input_limit(model)
        data = json.loads(messages[1].content)
        if "group" in data:
            name = data["group"]
            groups.add(name)
            view = data["overview"]
            if over_budget:
                assert view["module_ids"] == ["entry"] and view["domain_ids"] == ["users"]
                if name == "engineering":
                    check_summary(view["evidence"][0]["summary"])
                    assert view["evidence"][0]["source_paths"] == ["tests.py"]
                elif name == "business":
                    assert view["evidence"] == outline()["domains"]
                else:
                    assert view["evidence"] == outline()["modules"]
            else:
                check_summary(view["engineering"][0]["summary"])
            return reply({"documents": group_docs(name)})
        if "evidence" in messages[0].content:
            paths = sorted({item["path"] for item in data["materials"]})
            notes = [{"summary": "短证据", "source_paths": paths}]
            if not summaries:
                notes = notes * 5 + [{"summary": long, "source_paths": paths}]
            summaries.extend(notes)
            return reply({"evidence": notes})
        assert not seen_outline
        seen_outline = True
        notes = data["materials"]
        check_summary(notes[5]["summary"])
        assert notes[5]["source_paths"] == summaries[5]["source_paths"]
        assert notes[:5] + notes[6:] == summaries[:5] + summaries[6:]
        plan = outline()
        plan["engineering"][0]["summary"] = long
        return reply(plan)

    model = SimpleNamespace(profile={"max_input_tokens": 8000}, ainvoke=generate)
    docs = await generate_documents(model, snapshot(5000), ())
    assert seen_outline and len(docs) == 7 and groups == {"business", "engineering", "foundation"}
    assert "长摘要" not in caplog.text
    assert ("summary_trim step=outline" in caplog.text) == over_budget
    assert ("summary_trim step=engineering" in caplog.text) == over_budget


@pytest.mark.parametrize("stage", ["summarize", "outline"])
async def test_sensitive_tail_rejected_before_optional_truncation(stage):
    summary = "证据" * 9000 + "private-value"
    plan = outline()
    plan["modules"][0]["summary"] = summary

    async def generate(messages, config):
        if stage == "summarize":
            path = json.loads(messages[1].content)["materials"][0]["path"]
            return reply({"evidence": [{"summary": summary, "source_paths": [path]}]})
        return reply(plan)

    model = SimpleNamespace(profile={"max_input_tokens": 8000}, ainvoke=generate)
    data = snapshot(5000 if stage == "summarize" else 4)
    with pytest.raises(MemoryRuleError) as caught:
        await generate_documents(model, data, ("private-value",))
    assert caught.value.reason == "sensitive_summary"


def test_structural_overflow_preserves_original_input_and_document_constraints():
    model = SimpleNamespace(profile={"max_input_tokens": 150}, ainvoke=AsyncMock())
    note = {"summary": "完整摘要" * 200, "source_paths": ["path/" * 100 + "app.py"]}
    payload = {"materials": [note.copy()]}
    assert not fit_summaries(model, "test", payload, payload["materials"], step="outline")
    assert payload["materials"] == [note]
    model.ainvoke.assert_not_awaited()
    with pytest.raises(ValidationError):
        Evidence(summary="  ", source_paths=["app.py"])
    with pytest.raises(ValidationError, match="string_too_long"):
        Document(kind="operation", content="说明", summary="字" * 181, source_paths=["app.py"])
