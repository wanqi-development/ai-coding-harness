"""Choose one repository per execution turn and derive delivery from durable records."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.dao.plan_repositories import list_plan_repository_ids
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding, list_bindings
from ai_coding_harness.db.dao.structured_plans import list_plan_steps
from ai_coding_harness.db.models import PlanStep, PullRequest, WorkTask, WorkTaskRepository


@dataclass(frozen=True)
class RepositoryStage:
    binding: RepositoryBinding
    steps: tuple[PlanStep, ...]
    pull: PullRequest | None

    @property
    def verified(self) -> bool:
        return all(step.status == "done" for step in self.steps)

    @property
    def delivered(self) -> bool:
        return self.verified and self.pull is not None

    def payload(self) -> dict:
        return {
            "session_repo_id": self.binding.id,
            "full_name": self.binding.full_name,
            "repository": self.binding.url,
            "steps": [{"step_id": step.step_id, "status": step.status} for step in self.steps],
            "status": (
                "delivered" if self.delivered else "awaiting_pr" if self.verified
                else "blocked" if any(step.status == "failed" for step in self.steps) else "pending"
            ),
            "pr": (
                {"number": self.pull.number, "url": self.pull.url, "state": self.pull.state}
                if self.pull is not None else None
            ),
        }


async def list_repository_stages(
    db: AsyncSession, *, session_id: int, plan_id: int,
) -> tuple[RepositoryStage, ...]:
    order = await list_plan_repository_ids(db, session_id=session_id, plan_id=plan_id)
    if not order:
        return ()
    bindings = await list_bindings(db, session_id)
    steps = await list_plan_steps(db, plan_id)
    by_id = {binding.id: binding for binding in bindings}
    if any(binding_id not in by_id for binding_id in order):
        raise ValueError("方案仓库绑定缺失或不属于当前会话。")
    pulls = (await db.execute(
        select(WorkTaskRepository, PullRequest).join(WorkTaskRepository.task)
        .join(PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id)
        .where(
            WorkTask.plan_id == plan_id,
            PullRequest.plan_id == plan_id,
            PullRequest.state.in_(("open", "merged")),
        )
        .order_by(WorkTaskRepository.task_id.desc())
    )).all()
    result = []
    for binding_id in order:
        binding = by_id[binding_id]
        identity = (binding.platform, binding.owner, binding.name)
        pull = next((
            pull for task, pull in pulls
            if task.task.session_id == session_id and task.session_repo_id == binding_id
            and (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower())
            == identity
            and task.branch == pull.head_ref
            and task.base_ref == pull.base_ref
            and bool(task.latest_head_sha)
            and task.latest_head_sha == task.latest_commit_sha == pull.head_sha
        ), None)
        result.append(RepositoryStage(
            binding, tuple(step for step in steps if step.session_repo_id == binding_id),
            pull,
        ))
    return tuple(result)


def next_repository_stage(stages: tuple[RepositoryStage, ...]) -> RepositoryStage | None:
    # Complete validation and delivery in dependency order. A missing PR keeps
    # the current repository selected even when its last step passed.
    return next((stage for stage in stages if not stage.delivered), None)
