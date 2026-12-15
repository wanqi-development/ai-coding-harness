from dataclasses import replace
from uuid import uuid4

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import AgentSession
from ai_coding_harness.server.session_loader import load_worker_session
from ai_coding_harness.session.context import git_credentials_for, repository_spec_for
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.session_cache import MemorySessionCache
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.mark.asyncio
async def test_worker_refreshes_bindings_even_on_session_cache_hit(tmp_path):
    settings = Settings(
        _env_file=None, database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    cache = MemorySessionCache(ttl_seconds=60)
    first, second = uuid4(), uuid4()
    try:
        async with database.session() as db:
            rows = [AgentSession(public_id=public_id) for public_id in (first, second)]
            db.add_all(rows)
            await db.flush()
            for row in rows:
                await add_binding(
                    db, session_id=row.id, platform="github", owner="Team", name="Backend",
                    url="https://github.com/Team/Backend",
                )
            first_id, second_id = (row.id for row in rows)

        session = await load_worker_session(
            settings=settings, database=database, cache=cache, public_id=str(first),
        )
        assert [repo.name for repo in session.repositories.values()] == ["backend"]
        (backend,) = session.repositories.values()
        assert await cache.get(str(first)) is not None

        async with database.session() as db:
            await add_binding(
                db, session_id=first_id, platform="github", owner="team", name="frontend",
                url="https://github.com/team/frontend",
            )
            second_repos = await list_bindings(db, second_id)

        refreshed = await load_worker_session(
            settings=settings, database=database, cache=cache, public_id=str(first),
        )
        assert [repo.name for repo in refreshed.repositories.values()] == ["backend", "frontend"]
        assert refreshed.get_repository(backend.id).repository_id == second_repos[0].repository_id
        assert refreshed.get_repository(backend.id).id != second_repos[0].id
        with pytest.raises(ValueError, match="明确指定"):
            refreshed.get_repository()
        with pytest.raises(ValueError, match="未绑定"):
            refreshed.get_repository(second_repos[0].id)
        assert refreshed.repo is None and not refreshed.repo_url
    finally:
        await database.dispose()


def test_migration_backfills_shared_identity_for_existing_sessions():
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text

    from ai_coding_harness.db.models import RepositoryIdentity, SessionRepository, User

    migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                   "alembic/versions/19f4c7e526a8_session_repository_bindings.py"))
    engine = create_engine(postgres_url())
    try:
        with engine.begin() as connection:
            User.__table__.create(connection)
            AgentSession.__table__.create(connection)
            connection.exec_driver_sql("""
                CREATE TABLE repositories (
                    id BIGSERIAL PRIMARY KEY,
                    session_id BIGINT NOT NULL UNIQUE REFERENCES sessions(id),
                    owner TEXT NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    platform TEXT NOT NULL
                )
            """)
            for session_id, owner in ((1, "team"), (2, "TEAM")):
                connection.execute(AgentSession.__table__.insert().values(
                    id=session_id, public_id=uuid4(),
                ))
                connection.execute(text("""
                    INSERT INTO repositories (session_id, platform, owner, name, url)
                    VALUES (:sid, 'github', :owner, 'backend', 'https://github.com/team/backend')
                """), {"sid": session_id, "owner": owner})
            with Operations.context(MigrationContext.configure(connection)):
                migration["upgrade"]()
            identities = connection.execute(RepositoryIdentity.__table__.select()).all()
            bindings = connection.execute(
                SessionRepository.__table__.select().order_by(SessionRepository.session_id)
            ).all()
            assert len(identities) == 1
            assert [(b.session_id, b.repository_id) for b in bindings] == [
                (1, identities[0].id),
                (2, identities[0].id),
            ]
            assert connection.execute(text("SELECT count(*) FROM repositories")).scalar_one() == 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_create_session_with_equal_repositories_is_atomic(tmp_path):
    from sqlalchemy import select

    settings = Settings(
        _env_file=None, verify_repo_access=False,
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    manager = object.__new__(SessionManager)
    manager._db, manager._settings = database, settings
    try:
        with pytest.raises(ValueError, match="重复"):
            await manager.create_session(
                ["https://github.com/team/backend", "https://github.com/TEAM/Backend.git"],
            )
        async with database.session() as db:
            assert await db.scalar(select(AgentSession.id)) is None
        created = await manager.create_session(
            ["https://github.com/team/backend", "https://github.com/team/frontend"],
        )
        session = created.session
        another = await manager.create_session(["https://github.com/team/backend"])
        assert another.session.db_id != session.db_id
        assert session.repo is None
        async with database.session() as db:
            bindings = await list_bindings(db, created.session.db_id)
            assert created.session.repositories == {repo.id: repo for repo in bindings}
            assert [repo.name for repo in bindings] == ["backend", "frontend"]
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_credentials_follow_user_and_target_platform_without_entering_bindings(tmp_path):
    from ai_coding_harness.db.models import User

    settings = Settings(
        _env_file=None, verify_repo_access=False,
        github_access_token="global-github-token", gitee_access_token="global-gitee-token",
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    manager = object.__new__(SessionManager)
    manager._db, manager._settings = database, settings
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            await dao.upsert_user_settings(
                db, user_id=1, github_access_token="owner-github-token",
                gitee_access_token="owner-gitee-token", gitee_username="owner-gitee",
            )
        created = await manager.create_session(
            ["https://github.com/team/backend", "https://gitee.com/team/backend"], user_id=1,
        )
        session = created.session
        targets = {b.platform: repository_spec_for(session, b) for b in session.repositories.values()}
        assert targets["github"].token == "owner-github-token"
        assert targets["gitee"].token == "owner-gitee-token"
        assert targets["gitee"].git_username == "owner-gitee"
        assert "-token" not in repr(session)
        assert "-token" not in repr(session.repositories)
        cleared = replace(session, runtime_settings=replace(session.runtime_settings, github_access_token=""))
        assert git_credentials_for(cleared, Platform.GITHUB)[0] == ""
        mismatched = replace(session, runtime_settings=replace(session.runtime_settings, user_id=2))
        assert git_credentials_for(mismatched, Platform.GITEE)[0] == ""
    finally:
        await database.dispose()


def test_plan_repository_migration_backfills_legacy_steps_and_orders_dependencies():
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text

    migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                   "alembic/versions/b931e82c5120_plan_repository_order.py"))
    engine = create_engine(postgres_url())
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE plans (id INTEGER PRIMARY KEY, session_id INTEGER)")
            connection.exec_driver_sql(
                "CREATE TABLE session_repositories "
                "(id INTEGER PRIMARY KEY, session_id INTEGER, is_primary BOOLEAN)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE plan_steps (plan_id INTEGER, step_id TEXT, position INTEGER, "
                "session_repo_id INTEGER, depends_on JSON)"
            )
            connection.exec_driver_sql("INSERT INTO plans VALUES (81, 1)")
            connection.exec_driver_sql("INSERT INTO session_repositories VALUES (11, 1, true), (12, 1, false)")
            connection.exec_driver_sql(
                "INSERT INTO plan_steps VALUES "
                "(81, 'UI', 1, 12, '[\"API\"]'), "
                "(81, 'API', 2, NULL, '[\"Schema\"]'), "
                "(81, 'Schema', 3, NULL, '[]')"
            )
            with Operations.context(MigrationContext.configure(connection)):
                migration["upgrade"]()
            assert connection.execute(text(
                "SELECT session_repo_id FROM plan_steps ORDER BY position"
            )).scalars().all() == [12, 11, 11]
            assert connection.execute(text(
                "SELECT plan_id, session_repo_id, position FROM plan_repositories ORDER BY position"
            )).all() == [(81, 11, 1), (81, 12, 2)]
    finally:
        engine.dispose()
