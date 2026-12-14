"""Advisory overlap checks across session bindings of the same repository."""

from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import Plan, PlanRepository, PlanStep, SessionRepository

_ACTIVE_PLAN_STATUSES = ("draft", "awaiting_confirmation", "pending", "executing", "failed")


def scopes_overlap(left: Iterable[str], right: Iterable[str]) -> bool:
    """Compare repository-relative paths at directory boundaries."""
    a = tuple(path.rstrip("/").casefold() for path in left)
    b = tuple(path.rstrip("/").casefold() for path in right)
    return not a or not b or any(
        x == y or x.startswith(y + "/") or y.startswith(x + "/")
        for x in a for y in b
    )


async def count_plan_overlaps(
    db: AsyncSession, *, plan_id: int, session_id: int,
    targets: Iterable[tuple[int | None, Iterable[str]]],
) -> int:
    """Count distinct overlapping plans without disclosing other sessions' details."""
    bindings = (await db.scalars(
        select(SessionRepository).where(SessionRepository.session_id == session_id)
    )).all()
    identities = {binding.id: binding.repository_id for binding in bindings}
    sole_repository = bindings[0].repository_id if len(bindings) == 1 else None
    scopes = defaultdict(list)
    for binding_id, paths in targets:
        identity = sole_repository if binding_id is None else identities.get(binding_id)
        if identity is not None:
            scopes[identity].append(tuple(paths))
    if not scopes:
        return 0
    rows = await db.execute(
        select(Plan.id, SessionRepository.repository_id, PlanStep.write_scope)
        .join(PlanRepository, PlanRepository.plan_id == Plan.id)
        .join(SessionRepository, SessionRepository.id == PlanRepository.session_repo_id)
        .outerjoin(PlanStep, and_(
            PlanStep.plan_id == Plan.id, PlanStep.session_repo_id == PlanRepository.session_repo_id,
        ))
        .where(
            Plan.id != plan_id,
            SessionRepository.session_id == Plan.session_id,
            Plan.status.in_(_ACTIVE_PLAN_STATUSES),
            SessionRepository.repository_id.in_(scopes),
        )
    )
    return len({
        other_id for other_id, identity, other_scope in rows
        if any(scopes_overlap(scope, other_scope or ()) for scope in scopes[identity])
    })


async def count_overlapping_plans(
    db: AsyncSession, *, plan_id: int, session_id: int, paths: Iterable[str],
    session_repo_id: int | None = None,
) -> int:
    return await count_plan_overlaps(
        db, plan_id=plan_id, session_id=session_id, targets=[(session_repo_id, paths)],
    )
