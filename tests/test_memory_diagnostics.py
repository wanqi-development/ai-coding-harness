"""Only fixed, non-content failure details may reach the refresh log."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from ai_coding_harness.server.memory_diagnostics import failure_detail
from ai_coding_harness.server.memory_draft import (
    Draft,
    FoundationDraft,
    GroupDraft,
    _generate_groups,
    generate_documents,
    validate_documents,
)
from ai_coding_harness.server.memory_increment import Patch
from ai_coding_harness.server.memory_overview import Overview, build_overview
from ai_coding_harness.server.memory_requests import ask
from tests.memory_generation import publications
from tests.test_manual_memory import refresh, unbound
from tests.test_memory_graph import plan as generation_plan
from tests.test_memory_groups import group_response, outline, prepare, snapshot
from tests.test_memory_initialization import env, reply, response  # noqa: F401
from tests.test_memory_refresh import repo, state  # noqa: F401


async def test_failed_overview_logs_first_field_without_leaking_response_or_changing_tool(repo, caplog):  # noqa: F811
    prepare(repo)
    plan = generation_plan()
    plan["modules"]["PRIVATE-MODEL-TEXT"] = plan["modules"].pop("app")
    repo.model.ainvoke.return_value = AIMessage(
        content=json.dumps(plan), response_metadata={"finish_reason": "stop", "other": "PRIVATE-METADATA"},
    )
    turn = unbound(repo)
    result = await refresh(repo, turn)
    assert result["code"] == "MEMORY_REFRESH_FAILED" and result["details"]["stage"] == "generate"
    assert not result["details"]["timed_out"] and not publications(turn)
    assert (await state(repo)).commit_sha is None
    assert "string_pattern_mismatch" not in str(result)
    [record] = [r for r in caplog.records if "failure_stage=generate" in r.getMessage()]
    message = record.getMessage()
    assert "error_type=ValidationError failure_step=schema" in message
    assert "field=modules.<unknown> reason=string_pattern_mismatch error_count=1 finish_reason=stop" in message
    assert not record.exc_info and "PRIVATE" not in message and "app.py" not in message
    assert (await refresh(repo, turn))["details"]["reused"]
    assert repo.model.ainvoke.await_count == 3


@pytest.mark.parametrize(("case", "expected"), [
    ("source", "field=modules[0].source_paths reason=unknown_source"),
    ("summary", "field=modules[0].summary reason=sensitive_summary"),
    ("slug", "field=domains[0].slug reason=sensitive_slug"),
    ("duplicate", "field=domains[1].slug reason=duplicate_slug"),
    ("missing", "field=modules[0].slug reason=missing"),
    ("empty", "field=engineering[0].source_paths reason=too_short"),
])
async def test_semantic_and_schema_failures_have_bounded_locations(case, expected):
    plan = outline()
    if case == "source":
        plan["modules"][0]["source_paths"] = ["private/file.py"]
    elif case == "summary":
        plan["modules"][0]["summary"] = "private"
    elif case == "slug":
        plan["domains"][0]["slug"] = "private"
    elif case == "duplicate":
        plan["domains"] *= 2
    elif case == "missing":
        plan["modules"][0]["misspelled_slug"] = plan["modules"][0].pop("slug")
    else:
        plan["engineering"][0]["source_paths"] = []
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=reply(plan)))
    with pytest.raises(ValueError) as caught:
        await build_overview(model, snapshot(), ("private",))
    detail = failure_detail(caught.value)
    assert expected in detail and "private" not in detail and "\n" not in detail
    assert "failure_step=outline" in detail


@pytest.mark.parametrize("schema", [Draft, GroupDraft, Patch])
def test_document_and_increment_extra_fields_still_rejected_and_redacted(schema):
    data = Draft(documents=FoundationDraft.model_validate(response()).to_documents()).model_dump()
    data["documents"][0]["private\nfake=log"] = "private"
    key = "documents"
    if schema is Patch:
        data = {"upsert": data["documents"], "delete": []}
        key = "upsert"
    with pytest.raises(ValidationError) as caught:
        schema.model_validate_json(json.dumps(data))
    detail = failure_detail(caught.value)
    assert f"field={key}[0].<unknown> reason=extra_forbidden" in detail
    assert "private" not in detail and "\n" not in detail


async def test_parallel_summary_with_invalid_json_records_only_safe_finish_reason():
    model = SimpleNamespace(
        profile={"max_input_tokens": 6000},
        ainvoke=AsyncMock(return_value=AIMessage(
            content='{"evidence":[{"summary":"private', response_metadata={"finish_reason": "length"},
        )),
    )
    with pytest.raises(ValidationError) as caught:
        await build_overview(model, snapshot(5000), ())
    detail = failure_detail(caught.value)
    assert "failure_step=summarize field=$ reason=json_invalid" in detail
    assert "finish_reason=length" in detail and "private" not in detail


async def test_untrusted_finish_reason_and_provider_exception_do_not_appear():
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(
        content="private", response_metadata={"finish_reason": "private\ninjected"},
    )))
    with pytest.raises(ValidationError) as caught:
        await build_overview(model, snapshot(), ())
    detail = failure_detail(caught.value)
    assert "finish_reason=-" in detail and "private" not in detail
    error = ConnectionError("private")
    model.ainvoke.side_effect = error
    with pytest.raises(ConnectionError) as provider:
        await build_overview(model, snapshot(), ())
    assert provider.value is error
    detail = failure_detail(error)
    assert "error_type=ConnectionError failure_step=outline" in detail and "private" not in detail


async def test_over_budget_request_keeps_existing_rejection_before_model_call():
    model = SimpleNamespace(profile={"max_input_tokens": 80}, ainvoke=AsyncMock())
    with pytest.raises(ValueError, match="仓库记忆请求超出模型输入预算") as caught:
        await ask(model, "private", {"private": "x" * 1024})
    assert "reason=input_budget_exceeded" in failure_detail(caught.value)
    model.ainvoke.assert_not_awaited()


async def test_group_budget_failure_identifies_group_before_model_request():
    model = SimpleNamespace(profile={"max_input_tokens": 80}, ainvoke=AsyncMock())
    with pytest.raises(ValueError) as caught:
        await _generate_groups(model, snapshot(), (), Overview.model_validate(outline()))
    detail = failure_detail(caught.value)
    assert "failure_step=prepare field=$ reason=group_budget_exceeded" in detail
    assert "group=business document_kind=-" in detail
    model.ainvoke.assert_not_awaited()


@pytest.mark.parametrize(("group", "reason", "kind", "field"), [
    ("foundation", "unexpected_slug", "profile", "documents[4].slug"),
    ("foundation", "reserved_slug", "architecture", "documents[4].slug"),
    ("foundation", "duplicate_document", "architecture", "documents[4].slug"),
    ("business", "unknown_source", "feature", "documents[0].source_paths"),
    ("business", "missing_domain", "domain", "documents"),
    ("business", "unexpected_domain", "domain", "documents[1].slug"),
    ("business", "unknown_feature_domain", "feature", "documents[0].domain"),
    ("engineering", "sensitive_document", "operation", "documents[0].title"),
    ("engineering", "missing_slug", "operation", "documents[0].slug"),
    ("engineering", "duplicate_document", "operation", "documents[1].slug"),
    ("engineering", "unassigned_kind", "feature", "documents[0].kind"),
])
async def test_group_validation_identifies_document_without_disclosing_values(group, reason, kind, field):
    async def generate(messages, config):
        payload = json.loads(messages[1].content)
        if "materials" in payload:
            return reply(outline())
        data = group_response(payload["group"])
        if payload["group"] == group:
            docs = data.setdefault("documents", [])
            if group == "foundation":
                slug = {"unexpected_slug": "unused", "reserved_slug": "directory", "duplicate_document": "overview"}
                docs.append({**data["overview"], "kind": kind, "slug": slug[reason]})
            elif reason == "unknown_source":
                docs[0]["source_paths"] = ["private/file.py"]
            elif reason == "missing_domain":
                docs.pop(1)
            elif reason == "unexpected_domain":
                docs[1]["slug"] = "other-domain"
            elif reason == "unknown_feature_domain":
                docs[0]["domain"] = "other-domain"
            elif reason == "sensitive_document":
                docs[0]["title"] = "private"
            elif reason == "missing_slug":
                del docs[0]["slug"]
            elif reason == "duplicate_document":
                docs *= 2
            elif reason == "unassigned_kind":
                docs[0]["kind"] = "feature"
        result = reply(data)
        result.response_metadata = {"finish_reason": "stop"}
        return result

    with pytest.raises(ValueError) as caught:
        await generate_documents(SimpleNamespace(ainvoke=generate), snapshot(), ("private",))
    detail = failure_detail(caught.value)
    assert f"failure_step=validate field={field} reason={reason} " in detail
    assert f"finish_reason=stop group={group} document_kind={kind}" in detail
    assert all(value not in detail for value in ("private", "other-domain", "unused", ".py"))


@pytest.mark.parametrize(("case", "expected", "identity"), [
    ("request", "request field=- reason=exception", "engineering document_kind=-"),
    ("json", "parse field=$ reason=json_invalid", "engineering document_kind=-"),
    ("schema", "parse field=documents[0].<unknown> reason=extra_forbidden", "engineering document_kind=operation"),
    ("kind", "parse field=documents[0].kind reason=literal_error", "engineering document_kind=-"),
    ("merge", "merge field=documents reason=too_long", "- document_kind=-"),
])
async def test_group_failures_keep_safe_step_and_kind(case, expected, identity):
    async def generate(messages, config):
        data = json.loads(messages[1].content)
        if "materials" in data:
            return reply(outline())
        result = group_response(data["group"])
        if data["group"] == "engineering":
            docs = result["documents"]
            if case == "request":
                raise ConnectionError("private")
            if case == "json":
                return AIMessage(content='{"private":', response_metadata={"finish_reason": "length"})
            if case == "schema":
                docs[0]["private\nfake=log"] = "private"
            if case == "kind":
                docs[0]["kind"] = "private\nfake=log"
            if case == "merge":
                docs[:] = [{**docs[0], "slug": f"op-{i}"} for i in range(35)]
        return reply(result)

    with pytest.raises((ConnectionError, ValueError)) as caught:
        await generate_documents(SimpleNamespace(ainvoke=generate), snapshot(), ())
    detail = failure_detail(caught.value)
    assert f"failure_step={expected}" in detail and f"group={identity}" in detail
    if case == "json":
        assert "finish_reason=length" in detail
    assert "private" not in detail and "\n" not in detail


@pytest.mark.parametrize(("key", "kind"), [
    ("profile", "profile"), ("directory", "directory"), ("overview", "architecture"), ("modules", "architecture"),
])
async def test_missing_foundation_field_cannot_be_supplied_by_dynamic_documents(key, kind):
    async def generate(messages, config):
        payload = json.loads(messages[1].content)
        if "materials" in payload:
            return reply(outline())
        data = group_response(payload["group"])
        if payload["group"] == "foundation":
            slug = key if kind == "architecture" else ""
            data["documents"] = [{**data.pop(key), "kind": kind, "slug": slug}]
        return reply(data)

    with pytest.raises(ValidationError) as caught:
        await generate_documents(SimpleNamespace(ainvoke=generate), snapshot(), ())
    detail = failure_detail(caught.value)
    assert f"failure_step=parse field={key} reason=missing " in detail
    assert f"group=foundation document_kind={kind}" in detail


@pytest.mark.parametrize(("key", "reason"), [
    ("overview", "missing_architecture_overview"),
    ("modules", "missing_architecture_modules"),
    ("profile", "missing_required_document"),
])
def test_stored_documents_still_require_all_foundation_identities(key, reason):
    docs = FoundationDraft.model_validate(response()).to_documents()
    incomplete = [doc for doc in docs if (doc.slug or doc.kind) != key]
    with pytest.raises(ValueError) as caught:
        validate_documents(incomplete, ["app.py"], ())
    assert f"field=documents reason={reason} " in failure_detail(caught.value)


@pytest.mark.parametrize(("raw", "reason"), [
    ('{"PRIVATE": 1, "PRIVATE": 2}', "duplicate_key"),
    ('{"PRIVATE":', "invalid_json"),
])
def test_decode_diagnostics_never_log_unknown_keys(raw, reason):
    from ai_coding_harness.server.memory_diagnostics import response_step
    from ai_coding_harness.server.memory_protocol import decode_object

    with pytest.raises(ValueError) as error, response_step("decode"):
        decode_object(raw)
    detail = failure_detail(error.value)
    assert "failure_step=decode" in detail and f"reason={reason} " in detail
    assert "PRIVATE" not in detail
