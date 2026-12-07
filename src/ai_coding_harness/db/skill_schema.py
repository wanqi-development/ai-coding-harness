"""Upgrade the legacy inline Skill catalog without dropping published content."""

from sqlalchemy import MetaData, Table, inspect, select
from sqlalchemy.schema import AddConstraint

from ai_coding_harness.core.skill_spec import SkillDraft
from ai_coding_harness.db.dao.skills import package_rows
from ai_coding_harness.db.models import (
    PlatformSkill,
    PlatformSkillDraft,
    PlatformSkillDraftFile,
    PlatformSkillRole,
    PlatformSkillVersion,
    PlatformSkillVersionFile,
)


def upgrade_skill_schema(connection) -> None:
    versions = PlatformSkillVersion.__table__
    skills = PlatformSkill.__table__
    roles = PlatformSkillRole.__table__
    files = PlatformSkillVersionFile.__table__
    inspector = inspect(connection)
    if not inspector.has_table(skills.name) or any(
        column["name"] == "id" for column in inspector.get_columns(skills.name)
    ):
        return
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    for table in (roles, versions, skills):
        connection.exec_driver_sql(f"ALTER TABLE {table.name} RENAME TO legacy_{table.name}")
    for table in (
        skills,
        versions,
        roles,
        files,
        PlatformSkillDraft.__table__,
        PlatformSkillDraftFile.__table__,
    ):
        table.create(connection)
    if connection.dialect.name != "sqlite":
        constraint = next(item for item in skills.foreign_key_constraints if item.use_alter)
        connection.execute(AddConstraint(constraint))
    legacy = MetaData()
    old_skills, old_versions, old_roles = (
        Table(f"legacy_{table.name}", legacy, autoload_with=connection)
        for table in (skills, versions, roles)
    )
    ids = {}
    for old in connection.execute(select(old_skills)).mappings():
        ids[old["name"]] = (
            connection.scalar(
                skills.insert()
                .values(
                    name=old["name"],
                    created_by=old["created_by"],
                    created_at=old["created_at"],
                )
                .returning(skills.c.id)
            ),
            old["current_version"],
        )
    for old in connection.execute(select(old_versions)).mappings():
        skill_id, current = ids[old["skill_name"]]
        draft = SkillDraft.restore(old["document"], old.get("files"), old["references"])
        version_id = connection.scalar(
            versions.insert()
            .values(
                skill_id=skill_id,
                version=old["version"],
                description=old["description"],
                digest=draft.digest,
                trial_passed=old["trial_passed"],
                creation_run_id=old["creation_run_id"],
                published_by_user_id=old["published_by"],
                published_at=old["published_at"],
            )
            .returning(versions.c.id)
        )
        connection.execute(
            files.insert(), [{"version_id": version_id, **item} for item in package_rows(draft)]
        )
        if old["version"] == current:
            connection.execute(
                skills.update().where(skills.c.id == skill_id).values(current_version_id=version_id)
            )
    for old in connection.execute(select(old_roles)).mappings():
        connection.execute(
            roles.insert().values(
                skill_id=ids[old["skill_name"]][0],
                role=old["role"],
            )
        )
    for table in (old_roles, old_versions, old_skills):
        table.drop(connection)
