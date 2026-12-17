"""One-time import of the previously bundled skills into the skill catalog."""

from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import Connection, MetaData, Table, func, select

from ai_coding_harness.core.skill_spec import DEFAULT_BUILTINS, SkillFile, SkillPackage
from ai_coding_harness.db.dao.skills import package_rows
from ai_coding_harness.db.models import PlatformSkillVersionFile

_PREFIX = "ai-coding-harness:builtin-skill:"


def builtin_run_id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"{_PREFIX}{name}"))


def seed_builtin_skills(
    connection: Connection,
    source: Path,
    *,
    include_files: bool = True,
) -> None:
    metadata = MetaData()
    skills = Table("platform_skills", metadata, autoload_with=connection)
    versions = Table("platform_skill_versions", metadata, autoload_with=connection)
    bindings = Table("platform_skill_roles", metadata, autoload_with=connection)
    for name, roles in DEFAULT_BUILTINS.items():
        if connection.scalar(select(skills.c.name).where(skills.c.name == name)) is not None:
            continue
        directory = source / name
        draft = SkillPackage(
            document=(directory / "SKILL.md").read_text(encoding="utf-8"),
            files={
                file.relative_to(directory).as_posix(): SkillFile(
                    content=file.read_bytes(),
                    executable=bool(file.stat().st_mode & 0o111),
                )
                for file in sorted(directory.rglob("*"))
                if file.is_file() and file != directory / "SKILL.md"
            },
        )
        _, description = draft.metadata()
        if "current_version_id" in skills.c:
            skill_id = connection.scalar(skills.insert().values(name=name).returning(skills.c.id))
            version_id = connection.scalar(
                versions.insert()
                .values(
                    skill_id=skill_id,
                    version=1,
                    description=description,
                    digest=draft.digest,
                    creation_run_id=builtin_run_id(name),
                    **({"name": name, "published_at": func.now()} if "status" in versions.c else {}),
                )
                .returning(versions.c.id)
            )
            connection.execute(
                PlatformSkillVersionFile.__table__.insert(),
                [{"version_id": version_id, **item} for item in package_rows(draft)],
            )
            connection.execute(
                skills.update().where(skills.c.id == skill_id).values(current_version_id=version_id)
            )
            connection.execute(
                bindings.insert(), [{"skill_id": skill_id, "role": role} for role in sorted(roles)]
            )
        else:
            connection.execute(skills.insert().values(name=name, current_version=1))
            package = {"files": draft.pack()} if include_files and "files" in versions.c else {}
            connection.execute(
                versions.insert().values(
                    skill_name=name,
                    version=1,
                    description=description,
                    document=draft.document,
                    references=draft.references,
                    digest=draft.digest,
                    creation_run_id=builtin_run_id(name),
                    **package,
                )
            )
            connection.execute(
                bindings.insert(), [{"skill_name": name, "role": role} for role in sorted(roles)]
            )


def backfill_skill_files(connection: Connection) -> None:
    versions = Table("platform_skill_versions", MetaData(), autoload_with=connection)
    columns = versions.c
    selection = select(
        columns.skill_name,
        columns.version,
        columns.document,
        columns.references,
    ).where(columns.files.is_(None))
    for row in connection.execute(selection).all():
        draft = SkillPackage.restore(row.document, None, row.references)
        connection.execute(
            versions.update()
            .where(
                columns.skill_name == row.skill_name,
                columns.version == row.version,
            )
            .values(files=draft.pack())
        )
