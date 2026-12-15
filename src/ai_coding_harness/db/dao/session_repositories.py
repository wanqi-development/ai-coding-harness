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
    url: str
    platform: str
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def checkout_subdir(self) -> str:
        return f"repos/repo-{self.id}"


def repository_index(bindings: tuple[RepositoryBinding, ...]) -> dict[int, RepositoryBinding]:
    """Key by session_repositories.id, never the shared repository identity."""
    return {binding.id: binding for binding in bindings}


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
    url: str,
) -> None:
    repository_id = await ensure_repository_identity(db, platform=platform, owner=owner, name=name)
    db.add(SessionRepository(
        session_id=session_id, repository_id=repository_id, url=url,
    ))
    await db.flush()


async def list_bindings(db: AsyncSession, session_id: int) -> tuple[RepositoryBinding, ...]:
    rows = await db.execute(
        select(SessionRepository, RepositoryIdentity)
        .join(RepositoryIdentity, RepositoryIdentity.id == SessionRepository.repository_id)
        .where(SessionRepository.session_id == session_id)
        .order_by(SessionRepository.id)
    )
    return tuple(
        RepositoryBinding(row.id, row.repository_id, row.url, identity.platform, identity.owner_key, identity.name_key)
        for row, identity in rows
    )
