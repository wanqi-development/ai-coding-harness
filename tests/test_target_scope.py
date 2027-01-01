import pytest
from pydantic import ValidationError

from ai_coding_harness.server.turn.task_target import WorkTarget


@pytest.mark.parametrize("field", ["task_id", "review_id", "plan_id", "pr_number", "session_repo_id"])
@pytest.mark.parametrize("value", [0, -1])
def test_structured_binding_schema_rejects_nonpositive_identifiers(field, value):
    with pytest.raises(ValidationError):
        WorkTarget.model_validate({field: value})
