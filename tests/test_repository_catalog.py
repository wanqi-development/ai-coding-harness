from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ai_coding_harness.api.routes import repository_catalog, sessions
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import RegisteredRepository, User
from tests.sqlite_database import SQLiteTestDatabase


@pytest.mark.asyncio
async def test_only_registered_repositories_can_be_used_in_sessions(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, verify_repo_access=False,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'catalog.sqlite3'}",
    )
    database = SQLiteTestDatabase(settings)
    await database.prepare()
    async with database.session() as db:
        db.add_all([User(id=1, username="one"), User(id=2, username="two")])
        await db.flush()
        row = await dao.create_session(db, public_id=uuid4(), user_id=1)
        public_id = str(row.public_id)
        session = SimpleNamespace(db_id=row.id, public_id=public_id, user_id=row.user_id)

    async def resolve_session(request, session_id):
        assert session_id == public_id
        return session

    monkeypatch.setattr(sessions, "resolve_session", resolve_session)

    class Manager:
        async def create_session(self, url, *, user_id, additional_repositories):
            assert url == "https://github.com/team/backend"
            assert user_id == 1
            assert additional_repositories == (("https://github.com/team/web", "web"),)
            return SimpleNamespace(session=session, reused=True, workspace_status="ready")

        def settings_for(self, session):
            return settings

    app = FastAPI()
    app.state.database = database
    app.state.manager = Manager()
    app.state.settings = settings
    app.include_router(repository_catalog.router)
    app.include_router(sessions.router)

    @app.middleware("http")
    async def fake_auth(request, call_next):
        request.state.auth_user = SimpleNamespace(id=int(request.headers.get("x-test-user", "1")))
        return await call_next(request)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            route = "/me/repositories"
            backend = await client.post(route, json={"url": "https://github.com/team/backend.git"})
            assert backend.status_code == 201
            backend_id = backend.json()["repository_id"]
            assert backend.json()["display_name"] == "backend"
            duplicate = await client.post(route, json={"url": "https://github.com/TEAM/BACKEND"})
            assert duplicate.status_code == 409
            web = await client.post(route, json={"url": "https://github.com/team/web"})
            web_id = web.json()["repository_id"]
            assert (await client.patch(f"{route}/{web_id}", json={"display_name": "前端"})).status_code == 200

            other = {"x-test-user": "2"}
            assert (await client.get(route, headers=other)).json() == []
            assert (await client.post("/sessions", headers=other, json={"repository_id": backend_id})).status_code == 404
            assert (await client.post("/sessions", json={"repo_url": backend.json()["url"]})).status_code == 422
            assert (await client.post("/sessions", json={
                "repository_id": backend_id,
                "additional_repositories": [{"repository_id": backend_id, "alias": "other"}],
            })).status_code == 422
            created = await client.post("/sessions", json={
                "repository_id": backend_id,
                "additional_repositories": [{"repository_id": web_id, "alias": "web"}],
            })
            assert created.status_code == 200
            binding_route = f"/sessions/{public_id}/repositories"
            assert (await client.post(binding_route, json={"repo_url": web.json()["url"], "alias": "web"})).status_code == 422
            assert (await client.post(binding_route, json={"repository_id": web_id + 1, "alias": "web"})).status_code == 404
            bound = await client.post(binding_route, json={"repository_id": web_id, "alias": "web"})
            assert bound.status_code == 201
            assert [(row["repository_id"], row["alias"]) for row in bound.json()] == [(web_id, "web")]
    finally:
        await database.dispose()


def test_catalog_migration_backfills_each_owner_once():
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    from ai_coding_harness.db.models import AgentSession, RepositoryIdentity, SessionRepository

    migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                   "alembic/versions/c41f9509d2e7_registered_repositories.py"))
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        for model in (User, AgentSession, RepositoryIdentity, SessionRepository):
            model.__table__.create(db)
        db.execute(User.__table__.insert(), [{"id": 1, "username": "one"}, {"id": 2, "username": "two"}])
        db.execute(RepositoryIdentity.__table__.insert().values(
            id=10, platform="github", owner_key="team", name_key="backend",
        ))
        for session_id, user_id in enumerate((1, 1, 2, None), start=1):
            db.execute(AgentSession.__table__.insert().values(id=session_id, user_id=user_id, public_id=uuid4()))
            db.execute(SessionRepository.__table__.insert().values(
                session_id=session_id, repository_id=10, alias="primary", is_primary=True,
                url="https://github.com/team/backend",
            ))
        with Operations.context(MigrationContext.configure(db)):
            migration["upgrade"]()
        table = RegisteredRepository.__table__
        rows = db.execute(table.select().order_by(table.c.user_id)).all()
        assert [(row.user_id, row.repository_id, row.display_name) for row in rows] == [
            (1, 10, "backend"), (2, 10, "backend"),
        ]
    engine.dispose()
