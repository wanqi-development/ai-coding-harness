"""Verify the user-level credential version migration in an isolated PostgreSQL schema."""

import runpy
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.postgres_database import postgres_url


def test_user_credential_migration():
    migration = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/7ac2e438b901_user_credential_version.py"
    ))
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.exec_driver_sql("CREATE TABLE user_settings(user_id bigint PRIMARY KEY, github_username text)")
            db.exec_driver_sql("INSERT INTO user_settings VALUES (1, 'alice'), (3, 'bob')")
            db.exec_driver_sql("""
                CREATE TABLE sessions (
                    user_id bigint, credential_version integer, session_version integer DEFAULT 0,
                    workspace_volume text, last_active_at timestamptz, expires_at timestamptz
                )
            """)
            db.exec_driver_sql("""
                INSERT INTO sessions(user_id, credential_version)
                VALUES (1, 3), (1, 7), (2, 4), (NULL, 10)
            """)
            migration["upgrade"]()
            assert db.exec_driver_sql(
                "SELECT user_id, github_username, credential_version FROM user_settings ORDER BY user_id"
            ).all() == [(1, "alice", 7), (2, None, 4), (3, "bob", 0)]
            assert [c["name"] for c in sa.inspect(db).get_columns("sessions")] == ["user_id"]
            migration["downgrade"]()
            assert db.exec_driver_sql(
                "SELECT credential_version FROM sessions ORDER BY user_id"
            ).scalars().all() == [7, 7, 4, 0]
    finally:
        engine.dispose()
