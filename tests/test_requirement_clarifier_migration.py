"""Role migration preserves custom assignments and has an idempotent rollback."""

import runpy
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.postgres_database import postgres_url

MIGRATION = runpy.run_path(str(
    Path(__file__).resolve().parents[1]
    / "alembic/versions/74c13bd92a60_move_requirement_clarifier_to_planner.py"
))


@pytest.fixture(params=["sqlite", "postgresql"])
def catalog(request):
    engine = sa.create_engine("sqlite://" if request.param == "sqlite" else postgres_url())
    metadata = sa.MetaData()
    skills = sa.Table("platform_skills", metadata, sa.Column("id", sa.Integer, primary_key=True),
                      sa.Column("name", sa.String, unique=True))
    roles = sa.Table("platform_skill_roles", metadata, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("skill_id", sa.Integer), sa.Column("role", sa.String),
                     sa.UniqueConstraint("skill_id", "role"), sqlite_autoincrement=True)
    try:
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            metadata.create_all(connection)
            connection.execute(skills.insert(), [{"id": 1, "name": "requirement-clarifier"}, {"id": 2, "name": "other"}])
            connection.execute(roles.insert().values(skill_id=2, role="qa"))
            yield connection, skills, roles
    finally:
        engine.dispose()


def assigned(connection, roles, skill_id=1):
    return set(connection.scalars(sa.select(roles.c.role).where(roles.c.skill_id == skill_id)))


@pytest.mark.parametrize("original", [set(), {"qa"}, {"planner"}, {"qa", "planner"}, {"qa", "coder"}, {"coder"}])
def test_upgrade_repeat_and_rollback_preserve_original_roles(catalog, original):
    connection, _, roles = catalog
    for role in original:
        connection.execute(roles.insert().values(skill_id=1, role=role))
    expected = (original - {"qa"}) | {"planner"} if "qa" in original else original
    for _ in range(2):
        MIGRATION["upgrade"]()
        MIGRATION["upgrade"]()
        assert assigned(connection, roles) == expected
        assert assigned(connection, roles, 2) == {"qa"}
        MIGRATION["downgrade"]()
        MIGRATION["downgrade"]()
        assert assigned(connection, roles) == original
        assert not sa.inspect(connection).has_table(MIGRATION["_BACKUP"])


def test_absent_or_deleted_skill_does_not_reappear(catalog):
    connection, skills, roles = catalog
    connection.execute(skills.delete().where(skills.c.id == 1))
    MIGRATION["upgrade"]()
    MIGRATION["downgrade"]()
    assert connection.scalar(sa.select(skills.c.id).where(skills.c.id == 1)) is None
    assert assigned(connection, roles, 2) == {"qa"}


def test_rollback_keeps_planner_reassigned_after_upgrade(catalog):
    connection, _, roles = catalog
    connection.execute(roles.insert().values(skill_id=1, role="qa"))
    MIGRATION["upgrade"]()
    connection.execute(roles.delete().where(roles.c.skill_id == 1, roles.c.role == "planner"))
    connection.execute(roles.insert().values(skill_id=1, role="planner"))
    MIGRATION["downgrade"]()
    assert assigned(connection, roles) == {"qa", "planner"}
