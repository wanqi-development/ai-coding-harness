"""Upgrade the legacy inline Skill catalog without dropping published content."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    inspect,
    select,
)
from sqlalchemy.schema import AddConstraint

from ai_coding_harness.core.skill_spec import SkillDraft
from ai_coding_harness.db.dao.skills import package_rows
from ai_coding_harness.db.models import (
    PlatformSkill,
    PlatformSkillRole,
    PlatformSkillVersionFile,
)


def _normalized_tables():
    metadata = MetaData()
    for name in ("users", "sessions"):
        Table(name, metadata, Column("id", BigInteger, primary_key=True))
    identity = BigInteger().with_variant(Integer, "sqlite")
    skills = PlatformSkill.__table__.to_metadata(metadata)
    roles = PlatformSkillRole.__table__.to_metadata(metadata)
    files = PlatformSkillVersionFile.__table__.to_metadata(metadata)
    versions = Table(
        "platform_skill_versions", metadata,
        Column("id", identity, primary_key=True, autoincrement=True),
        Column("skill_id", BigInteger, ForeignKey("platform_skills.id", ondelete="CASCADE"), nullable=False),
        Column("version", Integer, nullable=False),
        Column("description", Text, nullable=False),
        Column("digest", String(64), nullable=False),
        Column("trial_passed", Boolean),
        Column("creation_run_id", String(36), nullable=False, unique=True),
        Column("published_by_user_id", BigInteger, ForeignKey("users.id", ondelete="SET NULL")),
        Column("published_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        UniqueConstraint("skill_id", "version", name="uq_skill_version_number"),
    )
    drafts = Table(
        "platform_skill_drafts", metadata,
        Column("id", identity, primary_key=True, autoincrement=True),
        Column("session_id", BigInteger, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        Column("owner_user_id", BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        Column("name", String(64), nullable=False),
        Column("revision", Integer, nullable=False),
        Column("base_version", Integer),
        Column("published_revision", Integer),
        UniqueConstraint("session_id", "owner_user_id", "name", name="uq_platform_skill_draft_owner"),
    )
    draft_files = Table(
        "platform_skill_draft_files", metadata,
        Column("id", identity, primary_key=True, autoincrement=True),
        Column("draft_id", BigInteger, ForeignKey("platform_skill_drafts.id", ondelete="CASCADE"), nullable=False),
        Column("path", String(512), nullable=False),
        Column("kind", String(16), nullable=False),
        Column("content", LargeBinary, nullable=False),
        Column("executable", Boolean, nullable=False),
        UniqueConstraint("draft_id", "path", name="uq_skill_draft_file_path"),
    )
    return skills, versions, roles, files, drafts, draft_files


def upgrade_skill_schema(connection) -> None:
    inspector = inspect(connection)
    if not inspector.has_table("platform_skills") or any(
        column["name"] == "id" for column in inspector.get_columns("platform_skills")
    ):
        return
    skills, versions, roles, files, drafts, draft_files = _normalized_tables()
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    for table in (roles, versions, skills):
        connection.exec_driver_sql(f"ALTER TABLE {table.name} RENAME TO legacy_{table.name}")
    for table in (skills, versions, roles, files, drafts, draft_files):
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
