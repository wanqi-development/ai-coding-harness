"""The legacy session schema can only be dropped when repository bindings exist."""

import runpy
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import DBAPIError

from tests.postgres_database import postgres_url

MIGRATION = Path(__file__).resolve().parents[1] / (
    "alembic/versions/5e74b8c2a190_drop_legacy_session_repository.py"
)


@pytest.fixture
def legacy_db():
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db:
            for statement in (
                (
                    "CREATE TABLE sessions (id BIGINT PRIMARY KEY, git_platform TEXT NOT NULL, "
                    "gitee_token TEXT, gitee_username TEXT, credential_version INTEGER NOT NULL)"
                ),
                (
                    "CREATE TABLE repositories (session_id BIGINT NOT NULL UNIQUE REFERENCES sessions(id), "
                    "platform TEXT NOT NULL, owner TEXT NOT NULL, name TEXT NOT NULL, url TEXT NOT NULL)"
                ),
                (
                    "CREATE TABLE repository_identities (id BIGINT PRIMARY KEY, platform TEXT NOT NULL, "
                    "owner_key TEXT NOT NULL, name_key TEXT NOT NULL)"
                ),
                (
                    "CREATE TABLE session_repositories (id BIGINT PRIMARY KEY, "
                    "session_id BIGINT NOT NULL REFERENCES sessions(id), "
                    "repository_id BIGINT NOT NULL REFERENCES repository_identities(id), url TEXT NOT NULL)"
                ),
                "CREATE TABLE user_settings (user_id BIGINT PRIMARY KEY, github_access_token TEXT NOT NULL)",
                "INSERT INTO sessions VALUES (1, 'github', 'stale', 'legacy-user', 3)",
                (
                    "INSERT INTO repositories VALUES "
                    "(1, 'github', 'Team', 'Backend', 'https://github.com/Team/Backend')"
                ),
                (
                    "INSERT INTO repository_identities VALUES (1, 'github', 'team', 'backend'), "
                    "(2, 'gitee', 'team', 'frontend')"
                ),
                (
                    "INSERT INTO session_repositories VALUES (11, 1, 1, 'https://github.com/team/backend'), "
                    "(12, 1, 2, 'https://gitee.com/team/frontend')"
                ),
                "INSERT INTO user_settings VALUES (1, 'current')",
            ):
                db.exec_driver_sql(statement)
            yield db
    finally:
        engine.dispose()


def test_retire_legacy_session_schema_preserves_bindings_and_user_credentials(legacy_db):
    db = legacy_db
    migration = runpy.run_path(str(MIGRATION))
    with Operations.context(MigrationContext.configure(db)):
        migration["upgrade"]()
        assert not sa.inspect(db).has_table("repositories")
        assert {col["name"] for col in sa.inspect(db).get_columns("sessions")} == {
            "id", "credential_version",
        }
        assert db.exec_driver_sql("SELECT credential_version FROM sessions").scalar_one() == 3
        assert db.exec_driver_sql("SELECT github_access_token FROM user_settings").scalar_one() == "current"
        assert db.exec_driver_sql(
            "SELECT id, repository_id FROM session_repositories ORDER BY id"
        ).all() == [(11, 1), (12, 2)]

        migration["downgrade"]()
        assert db.exec_driver_sql("SELECT platform, owner, name FROM repositories").one() == (
            "github", "team", "backend",
        )
        assert db.exec_driver_sql("SELECT git_platform, gitee_token FROM sessions").one() == (
            "github", None,
        )


def test_retire_legacy_session_schema_refuses_to_drop_unbound_repository(legacy_db):
    db = legacy_db
    migration = runpy.run_path(str(MIGRATION))
    db.exec_driver_sql("DELETE FROM session_repositories WHERE id = 11")
    with (
        pytest.raises(DBAPIError, match="Legacy repositories are missing session repository bindings"),
        db.begin_nested(),
        Operations.context(MigrationContext.configure(db)),
    ):
        migration["upgrade"]()

    assert db.exec_driver_sql("SELECT count(*) FROM repositories").scalar_one() == 1
    assert db.exec_driver_sql("SELECT gitee_token FROM sessions").scalar_one() == "stale"
