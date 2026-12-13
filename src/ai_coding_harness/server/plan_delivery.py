"""Choose one repository per execution turn and derive delivery from durable records."""

from __future__ import annotations

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.dao.session_repositories import RepositoryBinding, list_bindings
from ai_coding_harness.db.dao.structured_plans import list_plan_steps
from ai_coding_harness.db.models import PlanStep, PullRequest, RepositoryIdentity, WorkTask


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
            "alias": self.binding.alias,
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


def repository_order(steps, primary_id: int | None) -> tuple[int, ...]:
    """Collapse the step DAG into a repository DAG for serial delivery."""
    targets = {step.step_id: step.session_repo_id or primary_id for step in steps}
    graph = {}
    for step in steps:
        target = targets[step.step_id]
        if target is None:
            raise ValueError("方案步骤缺少仓库绑定。")
        dependencies = graph.setdefault(target, set())
        for step_id in step.depends_on:
            if step_id not in targets:
                raise ValueError(f"步骤 {step.step_id} 的依赖不存在。")
            before = targets[step_id]
            if before != target:
                dependencies.add(before)
    try:
        return tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError("仓库依赖来回交叉，不能按仓库串行交付；请调整方案依赖。") from exc


async def list_repository_stages(
    db: AsyncSession, *, session_id: int, plan_id: int,
) -> tuple[RepositoryStage, ...]:
    bindings = await list_bindings(db, session_id)
    steps = await list_plan_steps(db, plan_id)
    primary_id = next((binding.id for binding in bindings if binding.is_primary), None)
    if not steps or (not bindings and all(step.session_repo_id is None for step in steps)):
        return ()
    order = repository_order(steps, primary_id)
    by_id = {binding.id: binding for binding in bindings}
    if any(binding_id not in by_id for binding_id in order):
        raise ValueError("方案仓库绑定缺失或不属于当前会话。")
    identities = {
        row.id: row for row in (await db.scalars(
            select(RepositoryIdentity).where(
                RepositoryIdentity.id.in_([by_id[binding_id].repository_id for binding_id in order])
            )
        )).all()
    }
    pulls = (await db.execute(
        select(WorkTask, PullRequest)
        .join(PullRequest, PullRequest.id == WorkTask.pull_request_id)
        .where(
            WorkTask.plan_id == plan_id,
            PullRequest.plan_id == plan_id,
            PullRequest.state.in_(("open", "merged")),
        )
        .order_by(WorkTask.id.desc())
    )).all()
    result = []
    for binding_id in order:
        binding = by_id[binding_id]
        identity = identities[binding.repository_id]
        pull = next((
            pull for task, pull in pulls
            if (task.git_platform, task.owner.lower(), task.repo.lower())
            == (identity.platform, identity.owner_key, identity.name_key)
            and (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower())
            == (identity.platform, identity.owner_key, identity.name_key)
            and task.branch == pull.head_ref
            and task.base_ref == pull.base_ref
            and bool(task.latest_head_sha)
            and task.latest_head_sha == task.latest_commit_sha == pull.head_sha
        ), None)
        result.append(RepositoryStage(
            binding, tuple(step for step in steps if (step.session_repo_id or primary_id) == binding_id),
            pull,
        ))
    return tuple(result)


def next_repository_stage(stages: tuple[RepositoryStage, ...]) -> RepositoryStage | None:
    # Complete validation and delivery in dependency order. A missing PR keeps
    # the current repository selected even when its last step passed.
    return next((stage for stage in stages if not stage.delivered), None)
