"""Repository-scoped memory metadata. No Git, model or Store I/O inside transactions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import PullRequest, RepositoryIdentity, RepositoryMemoryState

from ._common import _now


async def get_memory_state(
    db: AsyncSession, *, repository_id: int, lock: bool = False,
) -> RepositoryMemoryState | None:
    return await db.get(
        RepositoryMemoryState, repository_id, with_for_update=lock, populate_existing=lock,
    )


async def ensure_memory_base(
    db: AsyncSession, *, repository_id: int, user_id: int, base_ref: str,
) -> RepositoryMemoryState:
    """Call after validating access and resolving a real branch for the user."""
    base_ref = base_ref.strip()
    if not base_ref:
        raise ValueError("仓库记忆缺少基准分支。")
    await db.execute(
        insert(RepositoryMemoryState)
        .values(repository_id=repository_id, config_user_id=user_id, base_ref=base_ref)
        .on_conflict_do_nothing(index_elements=["repository_id"])
    )
    row = await get_memory_state(db, repository_id=repository_id, lock=True)
    if row is None:
        raise ValueError("仓库记忆状态不存在。")
    if row.base_ref == base_ref:
        return row
    if row.config_user_id != user_id:
        raise ValueError("当前用户的目标分支与共享仓库记忆基准不一致。")
    if row.status in ("initializing", "refreshing"):
        raise ValueError("仓库记忆正在更新，稍后再切换基准。")
    row.base_ref = base_ref
    row.version += 1
    row.status = "pending"
    row.commit_sha = row.initialized_at = row.refreshed_at = None
    row.pr_scanned_until = row.last_error = None
    await db.flush()
    return row


async def advance_memory_scan(
    db: AsyncSession, *, repository_id: int, base_ref: str, version: int, until: datetime,
) -> bool:
    """Advance only after all pages in a scan have been recorded successfully."""
    if until.tzinfo is None:
        raise ValueError("PR 扫描时间必须包含时区。")
    state = RepositoryMemoryState
    result = await db.execute(
        update(state).where(
            state.repository_id == repository_id, state.base_ref == base_ref,
            state.version == version,
            state.pr_scanned_until.is_(None) | (state.pr_scanned_until < until),
        )  # Scanning must not extend a crashed generation's lease.
        .values(pr_scanned_until=until, updated_at=state.updated_at)
    )
    return result.rowcount == 1


async def begin_memory_update(
    db: AsyncSession, *, repository_id: int, base_ref: str, version: int,
) -> int:
    """Return a generation number to fence delayed or duplicate results."""
    row = await get_memory_state(db, repository_id=repository_id, lock=True)
    if row is None or row.base_ref != base_ref or row.version != version:
        raise ValueError("仓库记忆基准或版本已变化。")
    if row.status in ("initializing", "refreshing"):
        raise ValueError("仓库记忆正在更新。")
    row.version += 1
    row.status = "refreshing" if row.commit_sha else "initializing"
    row.last_error = None
    await db.flush()
    return row.version


def _merged_pulls(repository_id: int):
    return select(PullRequest).join(RepositoryIdentity, and_(
        RepositoryIdentity.platform == PullRequest.platform,
        RepositoryIdentity.owner_key == func.lower(PullRequest.repo_owner),
        RepositoryIdentity.name_key == func.lower(PullRequest.repo_name),
    )).where(RepositoryIdentity.id == repository_id, PullRequest.state == "merged")


async def pending_memory_pulls(db: AsyncSession, *, repository_id: int) -> list[PullRequest]:
    """A PR number is not a merge cursor. Include both platform and external merges."""
    state = await get_memory_state(db, repository_id=repository_id)
    if state is None:
        return []
    query = _merged_pulls(repository_id).where(
        PullRequest.base_ref == state.base_ref,
        PullRequest.memory_status.in_(("pending", "failed", "skipped"))
        | PullRequest.memory_status.is_(None),
    ).order_by(PullRequest.merged_at.nulls_last(), PullRequest.id)
    return list(await db.scalars(query))


async def finish_memory_update(
    db: AsyncSession, *, repository_id: int, version: int,
    commit_sha: str | None = None, covered_pull_ids: tuple[int, ...] = (),
    expected_merges: dict[int, str | None] | None = None,
) -> None:
    """Acknowledge only verified merges after publication. No SHA means failure."""
    row = await get_memory_state(db, repository_id=repository_id, lock=True)
    if not row or row.version != version or row.status not in ("initializing", "refreshing"):
        raise ValueError("仓库记忆更新结果已过期。")
    if commit_sha is None:
        if covered_pull_ids:
            raise ValueError("刷新失败不能确认 PR 已写入。")
        row.status = "failed"
        row.last_error = "仓库记忆更新失败"
    else:
        now = _now()
        if covered_pull_ids:
            query = _merged_pulls(repository_id).where(
                PullRequest.base_ref == row.base_ref, PullRequest.id.in_(covered_pull_ids),
            ).order_by(PullRequest.id).with_for_update(of=PullRequest)
            pulls = list(await db.scalars(query.execution_options(populate_existing=True)))
            if len(pulls) != len(set(covered_pull_ids)):
                raise ValueError("刷新结果包含不属于该仓库基准的 PR。")
            for pull in pulls:
                if expected_merges is not None and expected_merges[pull.id] != pull.merge_commit_sha:
                    raise ValueError("生成期间 PR 合并结果已变化。")
                pull.memory_status = "completed"
                pull.memory_synced_at = now
        row.commit_sha = commit_sha
        row.initialized_at = row.initialized_at or now
        row.refreshed_at = now
        row.status = "ready"
        row.last_error = None
    await db.flush()
