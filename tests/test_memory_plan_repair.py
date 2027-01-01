"""Planning failures and constrained repair of the original wire document."""

import pytest
from pydantic import ValidationError

from ai_coding_harness.server.memory_plan import AnalysisPlan
from ai_coding_harness.server.memory_plan_errors import Issue, PlanError, plan_issues
from ai_coding_harness.server.memory_plan_patch import apply_patch, permissions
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
    assert not permissions(data, errors(data))
    assert not permissions(data, [Issue((), "invalid_json")])
    with pytest.raises(PlanError):
        apply_patch(data, {"action": "patch_plan", "patches": [
            {"op": "replace", "path": "/documents", "value": {}},
        ]}, {})
