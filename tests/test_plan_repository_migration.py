"""Upgrade real legacy rows before removing the single-repository columns."""

import runpy
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.postgres_database import postgres_url

MIGRATION = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "alembic/versions/3ae42c7b91fd_normalize_plan_repositories.py"
))


@pytest.fixture
def legacy():
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db:
            for statement in (
                ("CREATE TABLE plans (id INTEGER PRIMARY KEY, session_id INTEGER, owner TEXT NOT NULL, "
                "repo TEXT NOT NULL, status TEXT)"),
                "CREATE TABLE repositories (session_id INTEGER, owner TEXT, name TEXT)",
                "CREATE TABLE repository_identities (id INTEGER PRIMARY KEY, owner_key TEXT, name_key TEXT)",
                "CREATE TABLE session_repositories (id INTEGER PRIMARY KEY, session_id INTEGER, repository_id INTEGER)",
                ("CREATE TABLE plan_steps (plan_id INTEGER, step_id TEXT, session_repo_id INTEGER, "
                "position INTEGER, depends_on JSON)"),
                ("CREATE TABLE plan_repositories (plan_id INTEGER, session_repo_id INTEGER, position INTEGER, "
                "PRIMARY KEY(plan_id, session_repo_id), UNIQUE(plan_id, position))"),
                "INSERT INTO repositories VALUES (1,'Team','Backend')",
                "INSERT INTO repository_identities VALUES (10,'team','backend'), (20,'team','frontend')",
                "INSERT INTO session_repositories VALUES (11,1,10), (12,1,20), (21,2,10)",
                "INSERT INTO plans VALUES (79,1,'Team','Backend','failed')",
            ):
                db.exec_driver_sql(statement)
            with Operations.context(MigrationContext.configure(db)):
                yield db
    finally:
        engine.dispose()


def test_preserves_order_and_repairs_only_missing_bindings(legacy):
    legacy.exec_driver_sql("""
        INSERT INTO plans VALUES (80,1,'Team','Backend','draft'), (81,1,'old','ignored','pending'),
                                 (82,1,'old','ignored','done'), (83,1,'Team','Frontend','done')
    """)
    legacy.exec_driver_sql("""
        INSERT INTO plan_steps VALUES (79,'API',NULL,1,'[]'),
          (81,'UI',12,1,'["API"]'), (81,'API',11,2,'[]'), (81,'Schema',11,3,'[]'),
          (82,'API',11,1,'[]'), (82,'UI',12,2,'[]')
    """)
    legacy.exec_driver_sql("INSERT INTO plan_repositories VALUES (82,12,1), (82,11,2)")
    MIGRATION["upgrade"]()
    assert not {"owner", "repo"} & {c["name"] for c in sa.inspect(legacy).get_columns("plans")}
    assert legacy.exec_driver_sql("SELECT session_repo_id FROM plan_steps WHERE plan_id=79").scalar_one() == 11
    assert legacy.exec_driver_sql("SELECT * FROM plan_repositories ORDER BY plan_id, position").all() == [
        (79, 11, 1), (81, 11, 1), (81, 12, 2), (82, 12, 1), (82, 11, 2), (83, 12, 1),
    ]
    MIGRATION["downgrade"]()
    assert legacy.exec_driver_sql("SELECT owner, repo FROM plans WHERE id=82").one() == ("team", "frontend")
    assert legacy.exec_driver_sql("SELECT owner, repo FROM plans WHERE id=80").one() == ("Team", "Backend")
    MIGRATION["upgrade"]()
    assert legacy.exec_driver_sql("SELECT count(*) FROM plan_repositories").scalar_one() == 6


@pytest.mark.parametrize("invalid", [
    "INSERT INTO plan_repositories VALUES (79,21,1)",
    "INSERT INTO plan_steps VALUES (79,'API',21,1,'[]')",
    "INSERT INTO session_repositories VALUES (13,1,10)",
    "INSERT INTO plan_steps VALUES (79,'API',11,1,'[]'), (79,'UI',NULL,2,'[]')",
    "INSERT INTO plan_steps VALUES (79,'API',11,1,'[\"UI\"]'), (79,'UI',12,2,'[\"API\"]')",
])
def test_ambiguous_or_invalid_bindings_abort_before_drop(legacy, invalid):
    legacy.exec_driver_sql(invalid)
    with pytest.raises(RuntimeError, match="Plan #79"):
        MIGRATION["upgrade"]()
    assert legacy.exec_driver_sql("SELECT owner, repo FROM plans").one() == ("Team", "Backend")


def test_scheduling_migration_preserves_existing_plans():
    migration = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/45a8c12bad90_plan_scheduling.py"
    ))
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.exec_driver_sql("CREATE TABLE plans (id INTEGER PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE plan_steps (status TEXT)")
            db.exec_driver_sql("INSERT INTO plans VALUES (1)")
            db.exec_driver_sql("INSERT INTO plan_steps VALUES ('running')")
            migration["upgrade"]()
            assert db.exec_driver_sql("SELECT id, summary, max_parallelism FROM plans").one() == (1, None, None)
            assert db.exec_driver_sql("SELECT status, read_scope, execution_token FROM plan_steps").one() == (
                "running", None, None,
            )
            migration["downgrade"]()
            assert db.exec_driver_sql("SELECT * FROM plan_steps").one() == ("running",)
            assert db.exec_driver_sql("SELECT * FROM plans").one() == (1,)
    finally:
        engine.dispose()
