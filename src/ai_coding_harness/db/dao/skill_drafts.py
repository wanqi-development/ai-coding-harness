"""Read and update the draft states of the shared Skill catalog."""

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.db.dao.skills import (
    DRAFT,
    SkillConflict,
    get_or_create_skill,
    package_rows,
    restore_package,
)
from ai_coding_harness.db.models import PlatformSkillVersion as Version
from ai_coding_harness.db.models import PlatformSkillVersionFile as File


def _scope(session_id, owner, name):
    return (
        Version.status == DRAFT, Version.session_id == session_id,
        Version.user_id == owner, Version.name == name,
    )


async def load_draft(database, session_id, owner, name):
    async with database.session() as db:
        rows = (
            await db.execute(
                select(Version, File)
                .join(File, File.version_id == Version.id)
                .where(*_scope(session_id, owner, name))
            )
        ).all()
    if rows:
        return rows[0][0], restore_package([file for _, file in rows])
    return None


async def draft_file(database, session_id, owner, name, path):
    async with database.session() as db:
        return await db.scalar(
            select(File).join(Version, Version.id == File.version_id)
            .where(*_scope(session_id, owner, name), File.path == path)
        )


async def has_draft(database, session_id, owner, name):
    async with database.session() as db:
        return await db.scalar(
            select(Version.id).where(*_scope(session_id, owner, name))
        ) is not None


async def persist(
    database, session_id, owner, name, bundle, *, expected_revision, base_version, run_id=None,
):
    actual_name, description = bundle.metadata()
    if name != actual_name or session_id is None or owner is None:
        raise SkillConflict("草稿名称或所属会话无效")
    digest = bundle.digest
    try:
        async with database.session() as db:
            if expected_revision is None:
                skill = await get_or_create_skill(db, name)
                draft = Version(
                    skill_id=skill.id, session_id=session_id, user_id=owner,
                    name=name, status=DRAFT, revision=1, base_version=base_version,
                    description=description, digest=digest, run_id=run_id,
                )
                db.add(draft)
                await db.flush()
            else:
                draft = await db.scalar(
                    update(Version)
                    .where(*_scope(session_id, owner, name), Version.revision == expected_revision)
                    .values(revision=expected_revision + 1, description=description, digest=digest)
                    .returning(Version)
                )
                if draft is None:
                    raise SkillConflict("草稿已变化，请重新读取当前修订")
                await db.execute(delete(File).where(File.version_id == draft.id))
            db.add_all(File(version_id=draft.id, **item) for item in package_rows(bundle))
        return draft
    except IntegrityError as exc:
        raise SkillConflict("已有同名活跃草稿，请在原会话继续编辑或为新草稿换一个名称") from exc
