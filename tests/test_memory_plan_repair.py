"""Planning failures and constrained repair of the original wire document."""

import json
from copy import deepcopy

import pytest
from pydantic import ValidationError

from ai_coding_harness.server.memory_plan import AnalysisPlan, parse_plan
from ai_coding_harness.server.memory_plan_errors import Issue, PlanError, plan_issues
from ai_coding_harness.server.memory_plan_patch import apply_patch, permissions
from ai_coding_harness.server.memory_plan_repair import submit
from tests.test_memory_graph import plan


def errors(data, terms=()):
    with pytest.raises(ValidationError) as error:
        AnalysisPlan.model_validate(data)
    return plan_issues(error.value, data, terms)


def test_all_schema_errors_and_union_paths():
    data = plan()
    data["documents"]["feature"]["user-login"] = {
        "op": "create", "summary": "x" * 236, "source_paths": ["app.py"] * 21,
        "title": 4, "call_chain": ["y" * 122],
    }
    found = {i.detail()["field"]: i.detail() for i in errors(data)}
    prefix = "documents.feature.user-login."
    assert len(found) == 4
    assert found[prefix + "summary"] == {
        "field": prefix + "summary", "reason": "string_too_long", "expected_max": 180, "actual_length": 236,
    }
    assert found[prefix + "source_paths"]["actual_length"] == 21
    assert found[prefix + "title"]["actual_type"] == "int"
    assert found[prefix + "call_chain[0]"]["expected_max"] == 120


@pytest.mark.parametrize("slug", ["secret-key", "unsafe/value", "a" * 65])
def test_dynamic_keys_are_sanitized_without_losing_the_suffix(slug):
    data = plan()
    data["documents"]["contract"][slug] = {"op": "create", "title": "x" * 125}
    details = [i.detail() for i in errors(data, ("secret-key",))]
    assert slug not in str(details) and "x" * 125 not in str(details)
    assert "documents.contract.<unknown>.title" in {d["field"] for d in details}


def test_only_authorized_changes_on_copy():
    data = plan()
    item = data["documents"]["foundation"]["profile"]
    item.update(domain="bad", call_chain=["a" * 121])
    del item["source_paths"]
    allowed = permissions(data, errors(data) + [
        Issue(("documents", "foundation", "profile", "domain"), "unexpected_domain"),
    ])
    prefix = "/documents/foundation/profile/"
    assert {k: v.op for k, v in allowed.items()} == {
        prefix + "source_paths": "add", prefix + "domain": "remove", prefix + "call_chain/0": "replace",
    }
    changes = [
        {"op": "add", "path": prefix + "source_paths", "value": ["app.py"]},
        {"op": "replace", "path": prefix + "call_chain/0", "value": "fixed"},
        {"op": "remove", "path": prefix + "domain"},
    ]
    result = apply_patch(data, {"action": "patch_plan", "patches": changes}, allowed)
    assert AnalysisPlan.model_validate(result).documents.foundation.profile.call_chain == ["fixed"]
    assert "source_paths" not in item and item["domain"] == "bad"
    for bad in [changes[0], dict(changes[1], path="/scope"), dict(changes[1], path=prefix + "../op"),
                dict(changes[2], value=None), dict(changes[0], op="replace"), dict(changes[1], path=prefix + "op")]:
        with pytest.raises(ValueError):
            apply_patch(data, {"action": "patch_plan", "patches": [changes[0], bad]}, allowed)
        assert "source_paths" not in item


def test_unknown_key_never_becomes_a_pointer():
    data = plan()
    data["documents"]["contract"]["private/path"] = {"op": "create"}
    data["documents"]["contract"]["stable"] = {"op": "create", "source_paths": ["app.py"]}
    allowed = permissions(data, errors(data))
    assert list(allowed) == ["/documents/contract"]
    fixed = {"corrected": {"op": "create"}, "stable": data["documents"]["contract"]["stable"]}
    assert apply_patch(data, patch("/documents/contract", fixed), allowed)["documents"]["contract"] == fixed
    with pytest.raises(PlanError):
        apply_patch(data, patch("/documents/contract", {**fixed, "stable": {}}), allowed)
    assert not permissions(data, [Issue((), "invalid_json")])
    with pytest.raises(PlanError):
        apply_patch(data, {"action": "patch_plan", "patches": [
            {"op": "replace", "path": "/documents", "value": {}},
        ]}, {})


class Context:
    instruction = "plan"
    finish = "stop"
    tokens = 1
    limit = 10000

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.data = {"context": {}}
        self.calls = []

    async def invoke(self):
        self.calls.append(deepcopy(self.data["context"]["correction"]))
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return json.dumps(result)


def validate(raw, info):
    return parse_plan(raw, paths={"app.py"}, previous=[], changes=set(), terms=("private-value",))


def patch(path, value):
    return {"action": "patch_plan", "patches": [{"op": "replace", "path": path, "value": value}]}


async def test_patch_rechecks_semantics_and_preserves_repairs():
    data = plan()
    data["repository"]["summary"] = "private-value" * 25
    data["modules"]["app"]["dependencies"] = ["absent"]
    ctx = Context(patch("/repository/summary", "fixed"), patch("/modules/app/dependencies", []))
    result = await submit(ctx, json.dumps(data), ("private-value",), validate)
    assert result.analysis.repository.summary == "fixed"
    assert not result.analysis.modules["app"].dependencies
    assert "private-value" not in str(ctx.calls)
    assert [c["attempt"] for c in ctx.calls] == [1, 2]
    assert ctx.calls[1]["allowed"] == {"/modules/app/dependencies": "replace"}


@pytest.mark.parametrize("raw", ['{"invalid":', '{"key":1,"key":2}'])
async def test_ambiguous_submission_requires_full_then_narrows(raw):
    data = plan()
    data["repository"]["summary"] = "x" * 181
    ctx = Context(data, patch("/repository/summary", "ok"))
    result = await submit(ctx, raw, (), validate)
    assert result.analysis.repository.summary == "ok"
    assert [c["mode"] for c in ctx.calls] == ["full", "patch"]


async def test_rejected_patch_cannot_expand_permission_or_reset_attempts():
    data = plan()
    data["repository"]["source_paths"] = ["absent"]
    ctx = Context(patch("/scope", "full"), plan())
    ctx.tokens = ctx.limit + 1
    with pytest.raises(ValidationError):
        await submit(ctx, json.dumps(data), (), validate)
    assert len(ctx.calls) == 2
    assert all(c["allowed"] == {"/repository/source_paths": "replace"} for c in ctx.calls)
    assert all(c["original_omitted"] and "original" not in c for c in ctx.calls)
    assert ctx.calls[1]["patch_error"] == "invalid_patch"


async def test_valid_submission_and_provider_error_do_not_retry():
    ctx = Context(TimeoutError())
    assert (await submit(ctx, json.dumps(plan()), (), validate)).targets
    assert not ctx.calls
    with pytest.raises(TimeoutError):
        await submit(ctx, "{", (), validate)
    assert len(ctx.calls) == 1


@pytest.mark.parametrize("oversize", [True, False])
async def test_all_reserved_architecture_keys_and_long_chain_in_one_round(oversize):
    data = plan()
    docs = data["documents"]
    docs["architecture"] = {k: deepcopy(docs["foundation"][k]) for k in ("overview", "modules")}
    docs["domain"]["user"] = {"op": "create", "title": "用户", "summary": "用户", "source_paths": ["app.py"]}
    docs["feature"]["login"] = {
        **docs["domain"]["user"], "domain": "user", "call_chain": ["x" * (122 if oversize else 120)],
    }
    patches = [{"op": "remove", "path": "/documents/architecture/" + name} for name in ("overview", "modules")]
    if oversize:
        patches.append({"op": "replace", "path": "/documents/feature/login/call_chain/0", "value": "登录"})
    ctx = Context({"action": "patch_plan", "patches": patches})
    result = await submit(ctx, json.dumps(data), (), validate)
    assert len(ctx.calls) == 1 and ctx.calls[0]["allowed"] == {p["path"]: p["op"] for p in patches}
    assert len(result.targets) == 6 and result.analysis.documents.architecture == {}
    assert result.analysis.documents.foundation.overview.op == "create"
