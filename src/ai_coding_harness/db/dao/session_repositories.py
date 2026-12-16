"""Persist normalized repository identities separately from session bindings."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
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
        return f"repos/repo-{self.repository_id}"


def repository_index(bindings: tuple[RepositoryBinding, ...]) -> dict[int, RepositoryBinding]:
    """Key by session_repositories.id, never the shared repository identity."""
    return {binding.id: binding for binding in bindings}


async def ensure_repository_identity(
    db: AsyncSession, *, platform: str, owner: str, name: str,
) -> int:
    identity = {"platform": platform.lower(), "owner_key": owner.lower(), "name_key": name.lower()}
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


async def bindings_by_session(
    db: AsyncSession, session_ids: list[int],
) -> dict[int, tuple[RepositoryBinding, ...]]:
    if not session_ids:
        return {}
    rows = await db.execute(
        select(SessionRepository, RepositoryIdentity)
        .join(RepositoryIdentity, RepositoryIdentity.id == SessionRepository.repository_id)
        .where(SessionRepository.session_id.in_(session_ids))
        .order_by(SessionRepository.id)
    )
    grouped: dict[int, list[RepositoryBinding]] = {}
    for row, identity in rows:
        grouped.setdefault(row.session_id, []).append(RepositoryBinding(
            row.id, row.repository_id, row.url, identity.platform, identity.owner_key, identity.name_key,
        ))
    return {key: tuple(items) for key, items in grouped.items()}


async def list_bindings(db: AsyncSession, session_id: int) -> tuple[RepositoryBinding, ...]:
    return (await bindings_by_session(db, [session_id])).get(session_id, ())
