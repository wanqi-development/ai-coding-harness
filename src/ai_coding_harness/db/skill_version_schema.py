"""Merge saved Skill drafts into the published version schema."""

from sqlalchemy import MetaData, Table, func, inspect, select
from sqlalchemy.schema import CreateIndex, CreateTable

from ai_coding_harness.db.dao.skills import DRAFT, restore_package
from ai_coding_harness.db.models import (
    PlatformSkill,
    PlatformSkillVersion,
    PlatformSkillVersionFile,
)


def needs_unified_skill_upgrade(connection) -> bool:
    inspector = inspect(connection)
    return inspector.has_table("platform_skill_drafts") or (
        inspector.has_table("platform_skill_versions")
        and not any(row["name"] == "status" for row in inspector.get_columns("platform_skill_versions"))
    )


def upgrade_unified_skill_schema(connection) -> None:
    if not needs_unified_skill_upgrade(connection):
        return

    metadata = MetaData()
    inspector = inspect(connection)
    drafts = files = None
    selection = None
    if inspector.has_table("platform_skill_drafts"):
        drafts = Table("platform_skill_drafts", metadata, autoload_with=connection)
        files = Table("platform_skill_draft_files", metadata, autoload_with=connection)
        selection = drafts.c.revision.is_distinct_from(drafts.c.published_revision)
        duplicates = connection.execute(
            select(drafts.c.name, func.count()).where(selection)
            .group_by(drafts.c.name).having(func.count() > 1).order_by(drafts.c.name)
        ).all()
        if duplicates:
            names = ", ".join(f"{name} ({count})" for name, count in duplicates)
            raise RuntimeError(f"发现跨会话同名的活跃 Skill 草稿，请先处理冲突：{names}")

    versions = PlatformSkillVersion.__table__
    if not any(row["name"] == "status" for row in inspector.get_columns(versions.name)):
        if connection.dialect.name == "sqlite":
            _upgrade_sqlite_versions(connection, versions)
        else:
            _upgrade_postgres_versions(connection)
        for index in versions.indexes:
            connection.execute(CreateIndex(index))

    if drafts is None:
        return
    skills = PlatformSkill.__table__
    version_files = PlatformSkillVersionFile.__table__
    for row in connection.execute(select(drafts).where(selection).order_by(drafts.c.id)).mappings():
        existing = connection.scalar(select(skills.c.id).where(skills.c.name == row["name"]))
        if existing is None:
            existing = connection.scalar(
                skills.insert().values(name=row["name"]).returning(skills.c.id)
            )
        rows = connection.execute(select(files).where(files.c.draft_id == row["id"])).all()
        package = restore_package(rows)
        _, description = package.metadata()
        version_id = connection.scalar(versions.insert().values(
            skill_id=existing, name=row["name"], status=DRAFT,
            session_id=row["session_id"], user_id=row["owner_user_id"],
            revision=row["revision"], base_version=row["base_version"],
            description=description, digest=package.digest,
        ).returning(versions.c.id))
        connection.execute(
            version_files.insert(),
            [
                {
                    "version_id": version_id, "path": file.path, "kind": file.kind,
                    "content": file.content, "executable": file.executable,
                }
                for file in rows
            ],
        )
    files.drop(connection)
    drafts.drop(connection)


def _upgrade_sqlite_versions(connection, versions) -> None:
    """Rebuild while foreign key actions are disabled by the caller."""
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar():
        raise RuntimeError("SQLite Skill upgrade must run with foreign key actions disabled")
    ddl = str(CreateTable(versions).compile(dialect=connection.dialect))
    connection.exec_driver_sql(ddl.replace("CREATE TABLE platform_skill_versions", "CREATE TABLE skill_versions_next", 1))
    connection.exec_driver_sql("""
        INSERT INTO skill_versions_next (
            id, skill_id, name, version, user_id, status, description, digest,
            trial_passed, creation_run_id, published_by_user_id, published_at
        )
        SELECT v.id, v.skill_id, s.name, v.version, v.published_by_user_id, 'published',
               v.description, v.digest, v.trial_passed, v.creation_run_id,
               v.published_by_user_id, v.published_at
        FROM platform_skill_versions AS v JOIN platform_skills AS s ON s.id = v.skill_id
    """)
    connection.exec_driver_sql("DROP TABLE platform_skill_versions")
    connection.exec_driver_sql("ALTER TABLE skill_versions_next RENAME TO platform_skill_versions")
    for table in ("platform_skills", "platform_skill_version_files", "platform_skill_versions"):
        if connection.exec_driver_sql(f"PRAGMA foreign_key_check({table})").first() is not None:
            raise RuntimeError(f"Skill upgrade produced inconsistent references in {table}")


def _upgrade_postgres_versions(connection) -> None:
    connection.exec_driver_sql("""
        ALTER TABLE platform_skill_versions
            ADD COLUMN name VARCHAR(64),
            ADD COLUMN session_id BIGINT REFERENCES sessions(id) ON DELETE SET NULL,
            ADD COLUMN user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
            ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'published',
            ADD COLUMN run_id VARCHAR(36),
            ADD COLUMN revision INTEGER,
            ADD COLUMN base_version INTEGER,
            ALTER COLUMN version DROP NOT NULL,
            ALTER COLUMN creation_run_id DROP NOT NULL,
            ALTER COLUMN published_at DROP NOT NULL,
            ALTER COLUMN published_at DROP DEFAULT,
            ADD CONSTRAINT ck_skill_version_status CHECK (
                (status = 'draft' AND version IS NULL) OR
                (status = 'published' AND version IS NOT NULL)
            )
    """)
    connection.exec_driver_sql("""
        UPDATE platform_skill_versions AS v
        SET name = s.name, user_id = v.published_by_user_id
        FROM platform_skills AS s WHERE s.id = v.skill_id
    """)
    connection.exec_driver_sql("ALTER TABLE platform_skill_versions ALTER COLUMN name SET NOT NULL")
