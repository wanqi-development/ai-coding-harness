"""Transactional Skill catalog and packages."""

from dataclasses import dataclass, field

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from ai_coding_harness.core.skill_spec import SkillDraft, SkillFile, file_kind
from ai_coding_harness.db.models import (
    PlatformSkill as Skill,
)
from ai_coding_harness.db.models import (
    PlatformSkillDraft as Draft,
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


class SkillConflict(ValueError):
    """Stale or duplicate Skill operation."""


@dataclass
class PublishedSkill:
    name: str
    version: Version
    roles: list[str] = field(default_factory=list)


def package_rows(draft: SkillDraft):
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


def restore_package(rows) -> SkillDraft:
    files = {row.path: SkillFile(content=row.content, executable=row.executable) for row in rows}
    main = files.pop("SKILL.md", None)
    if main is None:
        raise SkillConflict("Skill 包缺少 SKILL.md")
    return SkillDraft(document=main.content.decode("utf-8"), files=files)


async def catalog(database, name=None, *, roles=None) -> list[PublishedSkill]:
    stmt = (
        select(Skill.name, Version, Role.role)
        .join(Version, Version.id == Skill.current_version_id)
        .outerjoin(Role, Role.skill_id == Skill.id)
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


async def load_package(database, version_id: int) -> SkillDraft:
    async with database.session() as db:
        rows = (await db.scalars(select(File).where(File.version_id == version_id))).all()
    return restore_package(rows)


async def versions(database, name: str) -> list[Version]:
    async with database.session() as db:
        return list(
            await db.scalars(
                select(Version)
                .join(Skill, Skill.id == Version.skill_id)
                .where(Skill.name == name)
                .order_by(Version.version.desc())
            )
        )


async def get_version(database, name: str, version: int) -> Version | None:
    async with database.session() as db:
        return await db.scalar(
            select(Version)
            .join(Skill, Skill.id == Version.skill_id)
            .where(Skill.name == name, Version.version == version)
        )


async def published_by_run(database, run_id: str) -> Version | None:
    async with database.session() as db:
        return await db.scalar(select(Version).where(Version.creation_run_id == run_id))


def _current(name, version):
    return (
        select(Skill.id)
        .join(Version, Version.id == Skill.current_version_id)
        .where(Skill.name == name, Version.version == version)
    )


async def remove(database, name, expected_version):
    async with database.session() as db:
        removed = await db.scalar(
            delete(Skill).where(Skill.id.in_(_current(name, expected_version))).returning(Skill.id)
        )
    return removed is not None


async def _replace_roles(db, skill_id, roles):
    await db.execute(delete(Role).where(Role.skill_id == skill_id))
    db.add_all(Role(skill_id=skill_id, role=role) for role in sorted(set(roles)))


async def change_roles(database, name, roles, expected_version, action):
    async with database.session() as db:
        skill_id = await db.scalar(
            update(Skill)
            .where(Skill.id.in_(_current(name, expected_version)))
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
):
    name, description = draft.metadata()
    existing = await published_by_run(database, run_id)
    if existing is not None:
        return existing
    try:
        async with database.session() as db:
            if draft_id is not None:
                locked = await db.scalar(
                    update(Draft)
                    .where(
                        Draft.id == draft_id,
                        Draft.owner_user_id == actor_id,
                        Draft.revision == draft_revision,
                        Draft.published_revision.is_distinct_from(draft_revision),
                    )
                    .values(revision=Draft.revision)
                    .returning(Draft.id)
                )
                if locked is None:
                    prior = await db.scalar(
                        select(Version).where(Version.creation_run_id == run_id)
                    )
                    if prior is not None:
                        return prior
                    raise SkillConflict("草稿已变化或该修订已经发布")
            if expected_version is None:
                skill = Skill(name=name, created_by=actor_id)
                db.add(skill)
                await db.flush()
                skill_id = skill.id
            else:
                skill_id = await db.scalar(
                    update(Skill)
                    .where(Skill.id.in_(_current(name, expected_version)))
                    .values(current_version_id=Skill.current_version_id)
                    .returning(Skill.id)
                )
                if skill_id is None:
                    raise SkillConflict("Skill 已更新，请基于当前版本重新创建草稿")
            entry = Version(
                skill_id=skill_id,
                version=(expected_version or 0) + 1,
                description=description,
                digest=draft.digest,
                trial_passed=trial_passed,
                creation_run_id=run_id,
                published_by_user_id=actor_id,
            )
            db.add(entry)
            await db.flush()
            db.add_all(File(version_id=entry.id, **row) for row in package_rows(draft))
            await db.execute(
                update(Skill).where(Skill.id == skill_id).values(current_version_id=entry.id)
            )
            await _replace_roles(db, skill_id, roles)
            if draft_id is not None:
                await db.execute(
                    update(Draft)
                    .where(Draft.id == draft_id)
                    .values(
                        base_version=entry.version,
                        published_revision=draft_revision,
                    )
                )
        return entry
    except IntegrityError as exc:
        existing = await published_by_run(database, run_id)
        if existing is not None:
            return existing
        raise SkillConflict("Skill 已被其他操作更新，请重新核对版本") from exc
