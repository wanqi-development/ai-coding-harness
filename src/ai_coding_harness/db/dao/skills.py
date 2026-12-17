"""Transactional Skill catalog and packages."""

import logging
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from ai_coding_harness.core.skill_spec import SkillFile, SkillPackage, file_kind
from ai_coding_harness.db.models import (
    PlatformSkill as Skill,
)
from ai_coding_harness.db.models import (
    PlatformSkillRole as Role,
)
from ai_coding_harness.db.models import (
    PlatformSkillVersion as Version,
)
from ai_coding_harness.db.models import (
    PlatformSkillVersionFile as File,
)

logger = logging.getLogger(__name__)


class SkillConflict(ValueError):
    """Stale or duplicate Skill operation."""


DRAFT = "draft"
PUBLISHED = "published"


@dataclass
class PublishedSkill:
    name: str
    version: Version
    roles: list[str] = field(default_factory=list)


def package_rows(draft: SkillPackage):
    for path, file in {
        "SKILL.md": SkillFile(content=draft.document.encode("utf-8")),
        **draft.files,
    }.items():
        yield {
            "path": path,
            "kind": file_kind(path),
            "content": file.content,
            "executable": file.executable,
        }


def restore_package(rows) -> SkillPackage:
    files = {row.path: SkillFile(content=row.content, executable=row.executable) for row in rows}
    main = files.pop("SKILL.md", None)
    if main is None:
        raise SkillConflict("Skill 包缺少 SKILL.md")
    return SkillPackage(document=main.content.decode("utf-8"), files=files)


async def get_or_create_skill(db, name: str) -> Skill:
    skill = await db.scalar(select(Skill).where(Skill.name == name))
    if skill is None:
        skill = Skill(name=name)
        db.add(skill)
        await db.flush()
    return skill


async def catalog(database, name=None, *, roles=None) -> list[PublishedSkill]:
    stmt = (
        select(Skill.name, Version, Role.role)
        .join(Version, Version.id == Skill.current_version_id)
        .outerjoin(Role, Role.skill_id == Skill.id)
        .where(Version.status == PUBLISHED)
        .order_by(Skill.name, Role.role)
    )
    if name is not None:
        stmt = stmt.where(Skill.name == name)
    if roles is not None:
        stmt = stmt.where(Role.role.in_(roles)).options(
            load_only(Version.id, Version.description, Version.digest)
        )
    async with database.session() as db:
        rows = (await db.execute(stmt)).all()
    entries = {}
    for skill_name, version, role in rows:
        item = entries.setdefault(skill_name, PublishedSkill(skill_name, version))
        if role is not None:
            item.roles.append(role)
    return list(entries.values())


async def load_package(database, version_id: int) -> SkillPackage:
    return (await load_packages(database, {version_id}))[version_id]


async def load_packages(database, version_ids: set[int], *, skip_invalid: bool = False) -> dict[int, SkillPackage]:
    if not version_ids:
        return {}
    grouped = {version_id: [] for version_id in version_ids}
    async with database.session() as db:
        rows = (await db.scalars(select(File).where(File.version_id.in_(version_ids)))).all()
    for row in rows:
        grouped[row.version_id].append(row)
    packages = {}
    for version_id, files in grouped.items():
        try:
            packages[version_id] = restore_package(files)
        except ValueError:
            if not skip_invalid:
                raise
            logger.exception("跳过损坏的 Skill 包 version_id=%s", version_id)
    return packages


@dataclass(frozen=True, slots=True)
class PublishedManifest:
    version: Version
    roles: tuple[str, ...]
    paths: tuple[str, ...]


async def published_manifests(
    database, *, version_ids: set[int] | None = None, name: str | None = None,
) -> list[PublishedManifest]:
    """Read current publications with their roles, or exact published versions for resume."""
    if version_ids is not None and not version_ids:
        return []
    paths = select(func.array_agg(File.path)).where(File.version_id == Version.id).scalar_subquery()
    query = select(Version, paths).where(Version.status == PUBLISHED).order_by(Version.name, Version.id)
    if version_ids is None:
        roles = select(func.array_agg(Role.role)).where(Role.skill_id == Version.skill_id).scalar_subquery()
        query = query.join(Skill, Skill.current_version_id == Version.id).add_columns(roles)
    else:
        query = query.where(Version.id.in_(version_ids))
    if name is not None:
        query = query.where(Version.name == name)
    async with database.session() as db:
        rows = (await db.execute(query)).all()
    return [
        PublishedManifest(
            row[0], tuple(sorted(row[2] or ())) if version_ids is None else (),
            tuple(sorted({"SKILL.md", *(row[1] or ())})),
        )
        for row in rows
    ]


async def draft_manifests(database, *, session_id: int, user_id: int) -> list[tuple[Version, list[str]]]:
    """Read version metadata and paths without loading file contents."""
    query = (
        select(Version, File.path)
        .outerjoin(File, File.version_id == Version.id)
        .where(Version.status == DRAFT, Version.session_id == session_id, Version.user_id == user_id)
        .order_by(Version.name, File.path)
    )
    async with database.session() as db:
        rows = (await db.execute(query)).all()
    entries: dict[int, tuple[Version, list[str]]] = {}
    for version, path in rows:
        _, paths = entries.setdefault(version.id, (version, ["SKILL.md"]))
        if path is not None and path != "SKILL.md":
            paths.append(path)
    return list(entries.values())


async def versions(database, name: str) -> list[Version]:
    async with database.session() as db:
        return list(
            await db.scalars(
                select(Version)
                .join(Skill, Skill.id == Version.skill_id)
                .where(Skill.name == name, Version.status == PUBLISHED)
                .order_by(Version.version.desc())
            )
        )


async def get_version(database, name: str, version: int) -> Version | None:
    async with database.session() as db:
        return await db.scalar(
            select(Version)
            .join(Skill, Skill.id == Version.skill_id)
            .where(Skill.name == name, Version.version == version, Version.status == PUBLISHED)
        )


async def published_by_run(database, run_id: str) -> Version | None:
    async with database.session() as db:
        return await db.scalar(
            select(Version).where(Version.creation_run_id == run_id, Version.status == PUBLISHED)
        )


def _current_matches(name, version):
    expected = select(Version.id).where(
        Version.name == name, Version.version == version, Version.status == PUBLISHED,
    )
    return Skill.name == name, Skill.current_version_id.in_(expected)


async def remove(database, name, expected_version):
    async with database.session() as db:
        skill_id = await db.scalar(
            update(Skill).where(*_current_matches(name, expected_version))
            .values(current_version_id=None).returning(Skill.id)
        )
        if skill_id is None:
            return False
        await db.execute(delete(Role).where(Role.skill_id == skill_id))
        await db.execute(delete(Version).where(Version.skill_id == skill_id, Version.status == PUBLISHED))
    return True


async def _replace_roles(db, skill_id, roles):
    await db.execute(delete(Role).where(Role.skill_id == skill_id))
    db.add_all(Role(skill_id=skill_id, role=role) for role in sorted(set(roles)))


async def change_roles(database, name, roles, expected_version, action):
    async with database.session() as db:
        skill_id = await db.scalar(
            update(Skill)
            .where(*_current_matches(name, expected_version))
            .values(current_version_id=Skill.current_version_id)
            .returning(Skill.id)
        )
        if skill_id is None:
            return None
        current = set(await db.scalars(select(Role.role).where(Role.skill_id == skill_id)))
        target = set(roles)
        if action == "add":
            target |= current
        elif action == "remove":
            target = current - target
        await _replace_roles(db, skill_id, target)
    return sorted(target)


async def publish(
    database,
    draft,
    *,
    run_id,
    actor_id,
    roles,
    expected_version,
    trial_passed,
    draft_id=None,
    draft_revision=None,
    session_id=None,
):
    name, description = draft.metadata()
    existing = await published_by_run(database, run_id)
    if existing is not None:
        return existing
    try:
        async with database.session() as db:
            entry = None
            if draft_id is not None:
                entry = await db.scalar(
                    update(Version)
                    .where(
                        Version.id == draft_id, Version.status == DRAFT,
                        Version.name == name, Version.session_id == session_id,
                        Version.user_id == actor_id, Version.revision == draft_revision,
                        Version.digest == draft.digest,
                    )
                    .values(revision=Version.revision)
                    .returning(Version)
                )
                if entry is None:
                    prior = await db.scalar(
                        select(Version).where(Version.creation_run_id == run_id, Version.status == PUBLISHED)
                    )
                    if prior is not None:
                        return prior
                    raise SkillConflict("草稿已变化或该修订已经发布")

            skill = await get_or_create_skill(db, name)
            expected = (
                (Skill.current_version_id.is_(None),)
                if expected_version is None
                else _current_matches(name, expected_version)
            )
            skill_id = await db.scalar(
                update(Skill)
                .where(Skill.id == skill.id, *expected)
                .values(current_version_id=Skill.current_version_id)
                .returning(Skill.id)
            )
            if skill_id is None:
                raise SkillConflict("Skill 已更新，请基于当前版本重新创建草稿")

            create_files = entry is None
            if create_files:
                entry = Version(
                    skill_id=skill_id, name=name, description=description, digest=draft.digest,
                    session_id=session_id, user_id=actor_id,
                )
                db.add(entry)
            entry.version = (expected_version or 0) + 1
            entry.status = PUBLISHED
            entry.trial_passed = trial_passed
            entry.creation_run_id = run_id
            entry.published_by_user_id = actor_id
            entry.published_at = func.now()
            await db.flush()
            await db.refresh(entry, ["published_at"])
            if create_files:
                db.add_all(File(version_id=entry.id, **row) for row in package_rows(draft))
            await db.execute(
                update(Skill).where(Skill.id == skill_id).values(
                    current_version_id=entry.id, created_by=func.coalesce(Skill.created_by, actor_id),
                )
            )
            await _replace_roles(db, skill_id, roles)
        return entry
    except IntegrityError as exc:
        existing = await published_by_run(database, run_id)
        if existing is not None:
            return existing
        raise SkillConflict("Skill 已被其他操作更新，请重新核对版本") from exc
