"""Persist normalized repository identities separately from session bindings."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import RepositoryIdentity, SessionRepository


@dataclass(frozen=True)
class RepositoryBinding:
    id: int
    repository_id: int
    alias: str
    url: str
    platform: str
    is_primary: bool

    @property
    def checkout_subdir(self) -> str:
        return f"repos/repo-{self.id}"


async def ensure_repository_identity(
    db: AsyncSession, *, platform: str, owner: str, name: str,
) -> int:
    identity = {"platform": platform.lower(), "owner_key": owner.lower(), "name_key": name.lower()}
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    await db.execute(insert(RepositoryIdentity).values(**identity).on_conflict_do_nothing(
        index_elements=["platform", "owner_key", "name_key"],
    ))
    repository_id = await db.scalar(select(RepositoryIdentity.id).filter_by(**identity))
    assert repository_id is not None
    return repository_id


async def add_binding(
    db: AsyncSession, *, session_id: int, platform: str, owner: str, name: str,
    url: str, alias: str, is_primary: bool = False,
) -> None:
    repository_id = await ensure_repository_identity(db, platform=platform, owner=owner, name=name)
    db.add(SessionRepository(
        session_id=session_id, repository_id=repository_id, alias=alias,
        url=url, is_primary=is_primary,
    ))
    await db.flush()


async def list_bindings(db: AsyncSession, session_id: int) -> tuple[RepositoryBinding, ...]:
    rows = await db.execute(
        select(SessionRepository, RepositoryIdentity.platform)
        .join(RepositoryIdentity, RepositoryIdentity.id == SessionRepository.repository_id)
        .where(SessionRepository.session_id == session_id)
        .order_by(SessionRepository.is_primary.desc(), SessionRepository.id)
    )
    return tuple(
        RepositoryBinding(row.id, row.repository_id, row.alias, row.url, platform, row.is_primary)
        for row, platform in rows
    )
