"""Structured work targets retain identity across failures and checkpoint recovery."""

import json

import pytest
from pydantic import ValidationError

from ai_coding_harness.agent.target_scope import BindingError, TargetScope
from ai_coding_harness.server.turn.task_target import WorkTarget


@pytest.mark.parametrize("identity", [{"task_id": 21}, {"plan_id": 88}, {"pr_number": 3}, {"review_id": 19}])
def test_structured_target_prevents_repository_fallback(identity):
    scope = TargetScope()
    scope.select(**identity, session_repo_id=20, operation="verify")
    for field, value in identity.items():
        assert getattr(scope, field) == value
    with pytest.raises(BindingError, match="不能降级"):
        scope.check_repository_fallback()


@pytest.mark.parametrize("change", [
    {"task_id": 22}, {"task_id": None, "plan_id": 88}, {"task_id": None, "pr_number": 3},
    {"task_id": None}, {"review_id": 20}, {"session_repo_id": 23},
])
def test_failed_binding_retains_structured_target_after_checkpoint(change):
    scope = TargetScope()
    selected = {"task_id": 21, "review_id": 19, "session_repo_id": 20, "operation": "repair"}
    scope.select(**selected)
    scope.error("CHECKOUT_MISSING", "missing checkout")
    restored = TargetScope.model_validate_json(scope.model_dump_json())
    restored.select(**selected)
    with pytest.raises(BindingError) as error:
        restored.select(**{**selected, **change})
    assert error.value.code == "TARGET_MISMATCH"
    assert restored.task_id == 21 and restored.review_id == 19


def test_retry_can_correct_operation_without_changing_identity():
    scope = TargetScope()
    scope.select(task_id=21, operation="resume")
    failure = json.loads(scope.error("PLAN_DONE", "completed plan"))
    assert failure == {"ok": False, "code": "PLAN_DONE", "message": "completed plan"}
    scope.select(task_id=21, review_id=19, operation="repair")
    assert scope.operation == "repair" and scope.review_id == 19


def test_legacy_unknown_target_still_blocks_selection_and_repository_fallback():
    scope = TargetScope(failure="UNKNOWN_TARGET")
    with pytest.raises(BindingError):
        scope.select(task_id=21)
    with pytest.raises(BindingError):
        scope.check_repository_fallback()


@pytest.mark.parametrize("field", ["task_id", "review_id", "plan_id", "pr_number", "session_repo_id"])
@pytest.mark.parametrize("value", [0, -1])
def test_structured_binding_schema_rejects_nonpositive_identifiers(field, value):
    with pytest.raises(ValidationError):
        WorkTarget.model_validate({"requirement": "repair", field: value})


def test_omitted_review_reuses_the_established_review_constraint():
    scope = TargetScope(task_id=21, review_id=19)
    scope.select(task_id=21, operation="repair")
    assert scope.review_id == 19
