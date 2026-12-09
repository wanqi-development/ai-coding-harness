"""Session- and user-owned Skill drafts."""

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.db.dao.skills import SkillConflict, package_rows, restore_package
from ai_coding_harness.db.models import (
    PlatformSkillDraft as Draft,
)
from ai_coding_harness.db.models import (
    PlatformSkillDraftFile as File,
)


def _scope(session_id, owner):
    return (Draft.session_id == session_id, Draft.owner_user_id == owner)


async def load_draft(database, session_id, owner, name):
    async with database.session() as db:
        rows = (
            await db.execute(
                select(Draft, File)
                .join(File, File.draft_id == Draft.id)
                .where(*_scope(session_id, owner), Draft.name == name)
            )
        ).all()
    if rows:
        return rows[0][0], restore_package([file for _, file in rows])
    return None


async def draft_file(database, session_id, owner, name, path):
    async with database.session() as db:
        return await db.scalar(
            select(File)
            .join(Draft, Draft.id == File.draft_id)
            .where(*_scope(session_id, owner), Draft.name == name, File.path == path)
        )


async def has_draft(database, session_id, owner, name):
    async with database.session() as db:
        return (
            await db.scalar(
                select(Draft.id).where(
                    *_scope(session_id, owner),
                    Draft.name == name,
                )
            )
            is not None
        )


async def persist(database, session_id, owner, name, bundle, *, expected_revision, base_version):
    bundle.metadata()
    try:
        async with database.session() as db:
            if expected_revision is None:
                draft = Draft(
                    session_id=session_id,
                    owner_user_id=owner,
                    name=name,
                    revision=1,
                    base_version=base_version,
                )
                db.add(draft)
                await db.flush()
            else:
                draft = await db.scalar(
                    update(Draft)
                    .where(
                        *_scope(session_id, owner),
                        Draft.name == name,
                        Draft.revision == expected_revision,
                    )
                    .values(revision=expected_revision + 1)
                    .returning(Draft)
                )
                if draft is None:
                    raise SkillConflict("草稿已变化，请重新读取当前修订")
                await db.execute(delete(File).where(File.draft_id == draft.id))
            db.add_all(File(draft_id=draft.id, **item) for item in package_rows(bundle))
        return draft
    except IntegrityError as exc:
        raise SkillConflict("草稿已存在，请读取并传入当前修订号") from exc


async def list_unpublished_draft_revisions(database, session_id, owner):
    async with database.session() as db:
        return (
            await db.execute(
                select(Draft.name, Draft.revision).where(
                    *_scope(session_id, owner),
                    Draft.revision.is_distinct_from(Draft.published_revision),
                )
            )
        ).all()
