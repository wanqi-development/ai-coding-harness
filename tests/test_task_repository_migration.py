"""Backfill tasks by validated session identity, never by the latest matching repository."""

import runpy
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.postgres_database import postgres_url


def test_task_binding_migration_and_downgrade(caplog):
    migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                   "alembic/versions/7cd1f430aa62_work_task_session_repository.py"))
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db:
            for statement in (
                "CREATE TABLE sessions(id INTEGER PRIMARY KEY, user_id INTEGER)",
                "CREATE TABLE plans(id INTEGER PRIMARY KEY, session_id INTEGER)",
                "CREATE TABLE plan_repositories(plan_id INTEGER, session_repo_id INTEGER)",
                "CREATE TABLE repository_identities(id INTEGER PRIMARY KEY, platform TEXT, owner_key TEXT, name_key TEXT)",
                "CREATE TABLE session_repositories(id INTEGER PRIMARY KEY, session_id INTEGER, repository_id INTEGER)",
                "CREATE TABLE work_tasks(id INTEGER PRIMARY KEY, session_id INTEGER, user_id INTEGER, "
                "plan_id INTEGER, git_platform TEXT, owner TEXT, repo TEXT)",
                "INSERT INTO sessions VALUES (1,2), (2,2), (3,3)",
                "INSERT INTO plans VALUES (79,1)",
                "INSERT INTO plan_repositories VALUES (79,11)",
                "INSERT INTO repository_identities VALUES (1,'github','team','web'),(2,'gitee','team','web')",
                "INSERT INTO session_repositories VALUES (11,1,1),(12,1,2),(21,2,1),(31,3,1)",
                """INSERT INTO work_tasks VALUES
                    (1,1,2,NULL,'github','Team','Web'), (2,1,2,NULL,'github','team','web'),
                    (3,2,2,NULL,'github','team','web'), (4,NULL,2,79,'github','team','web'),
                    (5,1,2,NULL,'gitee','team','web'), (6,NULL,2,NULL,'github','team','web'),
                    (7,3,2,NULL,'github','team','web'), (8,2,2,79,'github','team','web'),
                    (9,1,2,79,'gitee','team','web')""",
            ):
                db.exec_driver_sql(statement)
            with Operations.context(MigrationContext.configure(db)):
                migration["upgrade"]()
                assert db.exec_driver_sql(
                    "SELECT session_id, session_repo_id FROM work_tasks ORDER BY id"
                ).all() == [(1, 11), (1, 11), (2, 21), (1, 11), (1, 12),
                            (None, None), (3, None), (2, None), (1, None)]
                assert "[6, 7, 8, 9]" in caplog.text
                db.exec_driver_sql("DELETE FROM session_repositories WHERE id = 21")
                assert db.exec_driver_sql("SELECT session_repo_id FROM work_tasks WHERE id=3").one() == (None,)
                migration["downgrade"]()
                assert "session_repo_id" not in {c["name"] for c in sa.inspect(db).get_columns("work_tasks")}
                assert db.exec_driver_sql("SELECT count(*) FROM work_tasks").scalar_one() == 9
    finally:
        engine.dispose()
