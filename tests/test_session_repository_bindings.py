from uuid import uuid4

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import AgentSession
from ai_coding_harness.server.session_loader import load_worker_session
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.session_cache import MemorySessionCache
from tests.sqlite_database import SQLiteTestDatabase


@pytest.mark.asyncio
async def test_worker_refreshes_bindings_even_on_session_cache_hit(tmp_path):
    settings = Settings(
        _env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'repositories.sqlite3'}",
    )
    database = SQLiteTestDatabase(settings)
    await database.prepare()
    cache = MemorySessionCache(ttl_seconds=60)
    first, second = uuid4(), uuid4()
    try:
        async with database.session() as db:
            rows = [AgentSession(public_id=public_id) for public_id in (first, second)]
            db.add_all(rows)
            await db.flush()
            for row in rows:
                await dao.create_repository(
                    db, session_id=row.id, platform="github", owner="Team", name="Backend",
                    url="https://github.com/Team/Backend",
                )
            first_id, second_id = (row.id for row in rows)

        manager = object.__new__(SessionManager)  # Only the static mapper is used.
        session = await load_worker_session(
            settings=settings, database=database, manager=manager, cache=cache, public_id=str(first),
        )
        assert [repo.alias for repo in session.repositories] == ["primary"]
        assert await cache.get(str(first)) is not None

        async with database.session() as db:
            await add_binding(
                db, session_id=first_id, platform="github", owner="team", name="frontend",
                url="https://github.com/team/frontend", alias="frontend",
            )
            second_repos = await list_bindings(db, second_id)

        refreshed = await load_worker_session(
            settings=settings, database=database, manager=manager, cache=cache, public_id=str(first),
        )
        assert [repo.alias for repo in refreshed.repositories] == ["primary", "frontend"]
        assert refreshed.repositories[0].repository_id == second_repos[0].repository_id
        assert refreshed.repositories[0].id != second_repos[0].id
        assert refreshed.repo.repo == "Backend"
    finally:
        await database.dispose()


def test_migration_backfills_shared_identity_for_existing_sessions():
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text

    from ai_coding_harness.db.models import Repository, RepositoryIdentity, SessionRepository

    migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                   "alembic/versions/19f4c7e526a8_session_repository_bindings.py"))
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            AgentSession.__table__.create(connection)
            Repository.__table__.create(connection)
            for session_id, owner in ((1, "team"), (2, "TEAM")):
                connection.execute(AgentSession.__table__.insert().values(
                    id=session_id, public_id=uuid4(),
                ))
                connection.execute(Repository.__table__.insert().values(
                    session_id=session_id, platform="github", owner=owner, name="backend",
                    url="https://github.com/team/backend",
                ))
            with Operations.context(MigrationContext.configure(connection)):
                migration["upgrade"]()
            identities = connection.execute(RepositoryIdentity.__table__.select()).all()
            bindings = connection.execute(
                SessionRepository.__table__.select().order_by(SessionRepository.session_id)
            ).all()
            assert len(identities) == 1
            assert [(b.session_id, b.repository_id, b.alias, b.is_primary) for b in bindings] == [
                (1, identities[0].id, "primary", True),
                (2, identities[0].id, "primary", True),
            ]
            assert connection.execute(text("SELECT count(*) FROM repositories")).scalar_one() == 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_create_session_with_additional_repositories_is_atomic(tmp_path):
    from sqlalchemy import select

    settings = Settings(
        _env_file=None, verify_repo_access=False,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'create_repositories.sqlite3'}",
    )
    database = SQLiteTestDatabase(settings)
    await database.prepare()
    manager = object.__new__(SessionManager)
    manager._db, manager._settings = database, settings
    try:
        with pytest.raises(ValueError, match="重复"):
            await manager.create_session(
                "https://github.com/team/backend",
                additional_repositories=(("https://github.com/TEAM/Backend.git", "same"),),
            )
        async with database.session() as db:
            assert await db.scalar(select(AgentSession.id)) is None
        created = await manager.create_session(
            "https://github.com/team/backend",
            additional_repositories=(("https://github.com/team/frontend", "frontend"),),
        )
        async with database.session() as db:
            bindings = await list_bindings(db, created.session.db_id)
            assert [repo.alias for repo in bindings] == ["primary", "frontend"]
    finally:
        await database.dispose()
