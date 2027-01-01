"""Planning failures and constrained repair of the original wire document."""

import pytest
from pydantic import ValidationError

from ai_coding_harness.server.memory_plan import AnalysisPlan
from ai_coding_harness.server.memory_plan_errors import plan_issues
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
