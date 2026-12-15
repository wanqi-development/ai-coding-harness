"""The verified workspace bound to a turn. No ORM instances or live resources."""

from dataclasses import dataclass
from typing import Literal

TaskOperation = Literal["execute", "resume", "verify", "deliver"]


@dataclass(frozen=True, slots=True)
class TaskContext:
    session_id: int
    session_repo_id: int
    repo_dir: str
    task_id: int | None = None
    plan_id: int | None = None
    pull_request_id: int | None = None
    branch: str | None = None
    base_ref: str | None = None
    operation: TaskOperation | None = None
    # A PR checkout is distinct from a plan or ordinary task that later creates a PR.
    pr_number: int | None = None

    @property
    def delivery_only(self) -> bool:
        return self.plan_id is not None and self.operation in {"verify", "deliver"}

    def checkpoint(self) -> dict[str, int | str | None]:
        """Save identity and pinned refs only. The worker reopens the actual checkout."""
        return {
            "session_id": self.session_id,
            "session_repo_id": self.session_repo_id,
            "task_id": self.task_id,
            "plan_id": self.plan_id,
            "pr_number": self.pr_number,
            "pull_request_id": self.pull_request_id,
            "branch": self.branch,
            "base_ref": self.base_ref,
            "operation": self.operation,
        }
