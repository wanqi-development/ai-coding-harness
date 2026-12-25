"""Move requirement clarification to planner and retain the previous assignment."""

import sqlalchemy as sa

from alembic import op

revision = "74c13bd92a60"
down_revision = "b104efe8c319"
branch_labels = None
depends_on = None

_BACKUP = "requirement_clarifier_role_backup"


def upgrade() -> None:
    connection = op.get_bind()
    metadata = sa.MetaData()
    skills = sa.Table("platform_skills", metadata, autoload_with=connection)
    roles = sa.Table("platform_skill_roles", metadata, autoload_with=connection)
    backup = sa.Table(
        _BACKUP, metadata,
        sa.Column("skill_id", sa.BigInteger, primary_key=True),
        sa.Column("added_planner_id", sa.BigInteger, nullable=True),
    )
    backup.create(connection, checkfirst=True)
    skill_id = connection.scalar(sa.select(skills.c.id).where(skills.c.name == "requirement-clarifier"))
    if skill_id is None or connection.scalar(sa.select(backup.c.skill_id).where(backup.c.skill_id == skill_id)):
        return
    assigned = dict(connection.execute(
        sa.select(roles.c.role, roles.c.id).where(roles.c.skill_id == skill_id),
    ).all())
    # Preserve deliberate unassignment, planner-only assignment and unrelated roles.
    if "qa" not in assigned:
        return
    added_id = None
    if "planner" not in assigned:
        added_id = connection.scalar(roles.insert().values(skill_id=skill_id, role="planner").returning(roles.c.id))
    connection.execute(backup.insert().values(skill_id=skill_id, added_planner_id=added_id))
    connection.execute(roles.delete().where(roles.c.skill_id == skill_id, roles.c.role == "qa"))


def downgrade() -> None:
    connection = op.get_bind()
    if not sa.inspect(connection).has_table(_BACKUP):
        return
    metadata = sa.MetaData()
    backup = sa.Table(_BACKUP, metadata, autoload_with=connection)
    skills = sa.Table("platform_skills", metadata, autoload_with=connection)
    roles = sa.Table("platform_skill_roles", metadata, autoload_with=connection)
    for row in connection.execute(sa.select(backup)).mappings():
        if connection.scalar(sa.select(skills.c.id).where(skills.c.id == row["skill_id"])) is None:
            continue
        qa = connection.scalar(sa.select(roles.c.id).where(roles.c.skill_id == row["skill_id"], roles.c.role == "qa"))
        if qa is None:
            connection.execute(roles.insert().values(skill_id=row["skill_id"], role="qa"))
        if row["added_planner_id"] is not None:
            connection.execute(roles.delete().where(
                roles.c.id == row["added_planner_id"], roles.c.skill_id == row["skill_id"], roles.c.role == "planner",
            ))
    backup.drop(connection)
