"""Graph-level scheduling tests with deterministic, asynchronous model calls."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.errors import NodeCancelledError

from ai_coding_harness.config import Settings
from ai_coding_harness.server import (
    memory_analysis,
    memory_evidence,
    memory_graph,
    memory_increment,
    memory_writer,
)
from ai_coding_harness.server.memory_basis import PriorMemory
from ai_coding_harness.server.memory_draft import VerifiedDocument
from ai_coding_harness.server.memory_graph import GenerationContext, build_generation_graph
from ai_coding_harness.server.memory_writer import WRITERS
from tests.memory_generation import profile_content
from tests.test_memory_fallback import client, factory
from tests.test_memory_graph import plan, previous

SHA = "a" * 40


def spec(path="app.py", **kwargs):
    return {
        "op": "create", "title": "接口", "summary": "说明", "source_paths": [path], **kwargs,
    }


def body(fixed):
    return {
        n: {"content": profile_content() if target["kind"] == "profile" else f"正文 {n}",
            "source_paths": target["source_paths"]}
        for n, target in fixed["targets"].items()
    }


@pytest.fixture
def generate(monkeypatch):
    async def tree(*args):
        return {"app.py": SHA, "other.py": "b" * 40}

    async def excerpts(sandbox, directory, files, paths, terms):
        return {p: f"code from {p}" for p in paths}

    for module in (memory_evidence, memory_graph, memory_increment):
        monkeypatch.setattr(module, "source_tree", tree)
    for module in (memory_analysis, memory_writer):
        monkeypatch.setattr(module, "read_excerpts", excerpts)

    async def run(response, writer, *, max_tokens=8192, prior=None):
        async def invoke(messages, **kwargs):
            data = json.loads(messages[1].content)
            fixed = data["context"]
            if "template" not in fixed:
                return AIMessage(content=json.dumps(response))
            result = await writer(fixed, data)
            return AIMessage(content=result if isinstance(result, str) else json.dumps(result))

        model = SimpleNamespace(ainvoke=invoke, max_tokens=max_tokens)
        ctx = GenerationContext(None, ".", model, Settings(_env_file=None),
                                project_url="https://gitee.com/test/demo", prior=prior or PriorMemory())
        graph = build_generation_graph()
        return await asyncio.wait_for(graph.ainvoke({"commit": SHA}, context=ctx), 10)

    return run


async def test_eight_writers_are_bounded_and_only_explicit_bodies_block(generate):
    response = plan()
    docs = response["documents"]
    docs["architecture"]["api"] = spec()
    docs["domain"]["users"] = spec()
    docs["feature"]["login"] = spec(domain="users", call_chain=["login"])
    docs["contract"]["api"] = spec(requires_body=[{"kind": "feature", "slug": "login"}])
    docs["operation"]["start"] = spec()
    docs["gaps"] = spec()
    docs["risks"] = spec()
    requests = []
    active = peak = 0

    async def write(fixed, data):
        nonlocal active, peak
        requests.append(fixed)
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return body(fixed)
        finally:
            active -= 1

    result = await generate(response, write)
    assert peak == 3 and active == 0
    assert {b.batch.writer for b in result["batches"].values()} == WRITERS.keys()
    assert len(requests) == 8
    assert len(result["draft"].documents) == 11
    assert {d.verified_commit for d in result["draft"].documents} == {SHA}
    feature = next(f for f in requests if "users" in f["domains"])
    assert not feature["upstream"]
    contract = next(f for f in requests if f["upstream"])
    assert contract["upstream"][0]["kind"] == "feature"
    assert contract["upstream"][0]["content"] == "正文 D007"
    assert all("plan" not in f for f in requests if len(f["targets"]) == 1)


async def test_one_bad_sub_batch_blocks_only_its_dependents(generate):
    response = plan()
    docs = response["documents"]
    docs["contract"] = {f"api-{i}": spec() for i in range(5)}
    docs["operation"]["start"] = spec(requires_body=[{"kind": "contract", "slug": "api-0"}])
    docs["risks"] = spec(requires_body=[{"kind": "operation", "slug": "start"}])
    calls = []

    async def write(fixed, data):
        calls.append(tuple(fixed["template"]))
        if "D005" in fixed["template"]:
            return {"D005": {"content": "private response", "source_paths": ["other.py"]}}
        return body(fixed)

    result = await generate(response, write, max_tokens=2000)
    assert result["draft"] is None
    assert len(calls) == 11 and len(set(calls)) == 9
    assert calls.count(("D005",)) == 3
    assert all(len(call) == 1 for call in calls)
    batches = result["batches"]
    assert batches["D005"].status == "failed" and not batches["D005"].documents
    assert "unknown_source" in batches["D005"].error
    assert "private response" not in str(batches)
    assert batches["D010"].status == batches["D011"].status == "blocked"
    assert all(batches[f"D00{i}"].status == "success" for i in range(6, 10))


async def test_atomic_batch_rejects_partial_invalid_result_and_preserves_siblings(generate):
    response = plan()
    response["documents"]["contract"] = {"one": spec(), "two": spec()}
    response["documents"]["risks"] = spec(requires_body=[{"kind": "contract", "slug": "one"}])

    async def write(fixed, data):
        returned = body(fixed)
        if "D006" in returned:
            del returned["D006"]
        return returned

    result = await generate(response, write)
    assert result["draft"] is None
    assert result["batches"]["D001"].status == "success"
    assert result["batches"]["D005"].status == "failed"
    assert [doc.slug for doc in result["batches"]["D005"].documents] == ["one"]
    assert result["batches"]["D007"].status == "blocked"


async def test_reused_body_can_supply_dependency(generate):
    old = VerifiedDocument(kind="contract", slug="old", source_paths=["app.py"],
                           verified_commit=SHA, content="旧接口")
    prior = PriorMemory((*previous(SHA), old))
    response = plan("reuse")
    response["documents"]["contract"]["old"] = {"op": "reuse"}
    response["documents"]["risks"] = spec(requires_body=[{"kind": "contract", "slug": "old"}])
    calls = []

    async def write(fixed, data):
        calls.append(fixed["upstream"])
        return body(fixed)

    result = await generate(response, write, prior=prior)
    assert len(calls) == 1 and calls[0][0]["content"] == "旧接口"
    assert len(result["draft"].documents) == 6
    assert result["draft"].documents[-1].kind == "risks"


async def test_domain_metadata_does_not_expose_the_body(generate):
    old = VerifiedDocument(kind="domain", slug="users", source_paths=["app.py"], title="用户",
                           summary="管理用户", verified_commit=SHA, content="old domain body")
    response = plan("reuse")
    docs = response["documents"]
    docs["domain"]["users"] = {"op": "reuse"}
    docs["feature"]["login"] = spec(domain="users")
    seen = []

    async def write(fixed, data):
        seen.append(fixed)
        return body(fixed)

    result = await generate(response, write, prior=PriorMemory((*previous(SHA), old)))
    assert result["draft"] is not None
    assert seen[0]["domains"]["users"]["summary"] == "管理用户"
    assert "old domain body" not in str(seen) and not seen[0]["upstream"]


async def test_smaller_fallback_output_limit_is_honored():
    primary = client("primary", None)
    backup = client("backup", None)
    backup.profile["max_output_tokens"] = 2100
    model = factory(primary, backup)()
    assert memory_writer.output_limit(model) == 2100
    primary.max_tokens = 1750
    assert memory_writer.output_limit(model) == 1750


async def test_impossible_output_budget_never_requests_a_draft(generate):
    async def unexpected(fixed, data):
        pytest.fail("oversized drafts cannot be sent")

    result = await generate(plan(), unexpected, max_tokens=256)
    assert result["draft"] is None
    assert len(result["batches"]) == 4
    assert all("group_budget_exceeded" in r.error for r in result["batches"].values())


async def test_cancel_escapes_the_graph(generate):
    async def cancel(fixed, data):
        raise asyncio.CancelledError

    with pytest.raises(NodeCancelledError) as error:
        await generate(plan(), cancel)
    assert isinstance(error.value.__cause__, asyncio.CancelledError)


async def test_external_cancel_drains_inflight_writers(generate):
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def wait(fixed, data):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(generate(plan(), wait))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()


async def test_sensitive_provider_failure_does_not_enter_state(generate):
    response = plan()
    response["documents"]["contract"]["one"] = spec()

    async def fail(fixed, data):
        if "D005" in fixed["template"]:
            raise RuntimeError("private provider payload")
        return body(fixed)

    result = await generate(response, fail)
    assert result["draft"] is None
    assert result["batches"]["D001"].status == "success"
    assert "private provider payload" not in str(result)


async def test_invalid_profile_is_never_consumed(generate):
    response = plan()
    response["documents"]["risks"] = spec(requires_body=[{"kind": "profile"}])

    async def invalid(fixed, data):
        assert not fixed["upstream"]
        returned = body(fixed)
        returned["D001"]["content"] = "not a profile"
        return returned

    result = await generate(response, invalid)
    assert result["batches"]["D001"].status == "failed"
    assert result["batches"]["D005"].status == "blocked"


async def test_long_chain_and_no_implicit_parallelism(generate):
    response = plan()
    docs = response["documents"]
    docs["contract"] = {
        f"v{i}": spec(requires_body=[{"kind": "contract", "slug": f"v{i-1}"}] if i else [])
        for i in range(36)
    }

    async def write(fixed, data):
        return body(fixed)

    result = await generate(response, write)
    assert len(result["draft"].documents) == 40
    assert len(result["batches"]) == 37


@pytest.mark.parametrize(("case", "step", "reason", "number", "extra"), [
    ("label", "schema", "extra_forbidden", "D001", "field=content.<unknown>"),
    ("length", "schema", "string_too_long", "D001", "expected_max=300 actual_length=301"),
    ("empty", "schema", "missing", "D001", "field=content.startup"),
    ("missing", "identity", "missing_number", "D003", "expected_count=1 actual_count=0"),
    ("extra", "identity", "unexpected_number", None, "expected_count=4 actual_count=5"),
    ("paths", "schema", "too_long", "D002", "expected_max=20 actual_length=21"),
    ("schema", "schema", "missing", "D004", "field=source_paths"),
    ("evidence", "evidence", "unknown_source", "D002", "field=documents[0].source_paths"),
])
async def test_writer_diagnostics_identify_the_failing_document(generate, case, step, reason, number, extra):
    async def invalid(fixed, data):
        result = body(fixed)
        if case == "label":
            result["D001"]["content"]["PRIVATE"] = "text"
        elif case == "length":
            result["D001"]["content"]["tech_stack"] = "字" * 301
        elif case == "empty":
            del result["D001"]["content"]["startup"]
        elif case == "missing":
            del result["D003"]
        elif case == "extra":
            result["D999"] = result["D001"]
        elif case == "paths":
            result["D002"]["source_paths"] = ["PRIVATE.py"] * 21
        elif case == "schema":
            del result["D004"]["source_paths"]
        else:
            result["D002"]["source_paths"] = ["PRIVATE.py"]
        return result

    result = await generate(plan(), invalid)
    detail = result["batches"]["D001"].error
    assert f"failure_step={step} " in detail and f"reason={reason} " in detail
    assert extra in detail and "PRIVATE" not in detail and "D999" not in detail
    if number:
        assert f"document={number}" in detail
