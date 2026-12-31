"""Repository-scoped memory metadata. No Git, model or Store I/O inside transactions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import RepositoryMemoryState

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
    row.last_error = None
    await db.flush()
    return row


async def begin_memory_update(
    db: AsyncSession, *, repository_id: int, base_ref: str, version: int,
    claim_expires_at: datetime | None = None,
) -> int:
    """Return a generation number to fence delayed or duplicate results."""
    row = await get_memory_state(db, repository_id=repository_id, lock=True)
    if row is None or row.base_ref != base_ref or row.version != version:
        raise ValueError("仓库记忆基准或版本已变化。")
    if row.status in ("initializing", "refreshing"):
        raise ValueError("仓库记忆正在更新。")
    row.version += 1
    row.status = "refreshing" if row.commit_sha else "initializing"
    row.claim_expires_at = claim_expires_at
    row.last_error = None
    await db.flush()
    return row.version


async def _active_claim(db: AsyncSession, repository_id: int, version: int) -> RepositoryMemoryState:
    row = await get_memory_state(db, repository_id=repository_id, lock=True)
    if not row or row.version != version or row.status not in ("initializing", "refreshing"):
        raise ValueError("仓库记忆更新结果已过期。")
    return row


async def require_memory_writer(
    db: AsyncSession, *, repository_id: int, version: int, base_ref: str, previous: str | None,
) -> None:
    """Lock the live claim before replacing repository recovery state."""
    row = await _active_claim(db, repository_id, version)
    if (row.base_ref != base_ref or row.commit_sha != previous
            or row.claim_expires_at is None or row.claim_expires_at <= _now()):
        raise ValueError("仓库记忆刷新权或基准已失效。")


async def reschedule_memory_update(
    db: AsyncSession, *, repository_id: int, version: int, claim_expires_at: datetime,
) -> None:
    """Only the current writer may change its expiry when switching modes."""
    row = await _active_claim(db, repository_id, version)
    if row.claim_expires_at is not None and row.claim_expires_at <= _now():
        raise ValueError("仓库记忆更新结果已过期。")
    row.claim_expires_at = claim_expires_at
    await db.flush()


async def finish_memory_update(
    db: AsyncSession, *, repository_id: int, version: int,
    commit_sha: str | None = None,
) -> None:
    """Only a completed publication advances the repository baseline."""
    row = await _active_claim(db, repository_id, version)
    if commit_sha is None:
        row.status = "failed"
        row.last_error = "仓库记忆更新失败"
    else:
        now = _now()
        if row.claim_expires_at is not None and row.claim_expires_at <= now:
            raise ValueError("仓库记忆更新结果已过期。")
        row.commit_sha = commit_sha
        row.initialized_at = row.initialized_at or now
        row.refreshed_at = now
        row.status = "ready"
        row.last_error = None
    row.claim_expires_at = None
    await db.flush()
