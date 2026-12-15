"""Persist the repository projection of a plan's step graph."""

from graphlib import CycleError, TopologicalSorter

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import Plan, PlanRepository, SessionRepository


def repository_order(steps) -> tuple[int, ...]:
    """Collapse the step DAG into a repository DAG for serial delivery."""
    targets = {step.step_id: step.session_repo_id for step in steps}
    graph = {}
    for step in steps:
        target = targets[step.step_id]
        if target is None:
            raise ValueError("方案步骤缺少仓库绑定。")
        dependencies = graph.setdefault(target, {})
        for step_id in step.depends_on:
            if step_id not in targets:
                raise ValueError(f"步骤 {step.step_id} 的依赖不存在。")
            before = targets[step_id]
            if before != target:
                dependencies[before] = None
    try:
        return tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError("仓库依赖来回交叉，不能按仓库串行交付；请调整方案依赖。") from exc


async def list_plan_repository_ids(db: AsyncSession, *, session_id: int, plan_id: int) -> tuple[int, ...]:
    return tuple(await db.scalars(
        select(PlanRepository.session_repo_id)
        .join(Plan, Plan.id == PlanRepository.plan_id)
        .join(SessionRepository, SessionRepository.id == PlanRepository.session_repo_id)
        .where(Plan.id == plan_id, Plan.session_id == session_id, SessionRepository.session_id == session_id)
        .order_by(PlanRepository.position)
    ))


async def sync_plan_repositories(
    db: AsyncSession, *, plan: Plan, steps, binding_ids: set[int],
) -> tuple[int, ...]:
    # Repository-free historical plans have no delivery stages.
    order = repository_order(steps) if binding_ids or any(step.session_repo_id for step in steps) else ()
    if not set(order) <= binding_ids:
        raise ValueError("方案仓库绑定缺失或不属于当前会话。")
    if order == await list_plan_repository_ids(db, session_id=plan.session_id, plan_id=plan.id):
        return order
    await db.execute(delete(PlanRepository).where(PlanRepository.plan_id == plan.id))
    db.add_all([
        PlanRepository(plan_id=plan.id, session_repo_id=binding_id, position=position)
        for position, binding_id in enumerate(order, 1)
    ])
    await db.flush()
    return order
