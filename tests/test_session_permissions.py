from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from ai_coding_harness.api.routes import chat, repo, repository_catalog, sessions
from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao.session_repositories import add_binding
from ai_coding_harness.db.models import AgentSession, SessionRecord, User
from ai_coding_harness.server.session_loader import load_worker_session
from ai_coding_harness.session.session_cache import MemorySessionCache
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.mark.asyncio
async def test_session_owner_and_read_only_admin_access(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url=postgres_url(),
    )
    db = PostgresTestDatabase(settings)
    await db.prepare()
    public_id = uuid4()
    try:
        async with db.session() as session:
            session.add_all([User(id=1, username="owner"), User(id=2, username="other")])
            await session.flush()
            row = AgentSession(public_id=public_id, user_id=1)
            session.add(row)
            await session.flush()
            await add_binding(
                session, session_id=row.id, owner="owner", name="repo",
                url="https://github.com/owner/repo", platform="github",
            )
            session.add(SessionRecord(
                session_id=row.id, type="assistant", created_at=datetime.fromisoformat("2026-12-05T10:30:00"),
            ))

        async def subscribe(session_id, after, **kwargs):
            assert session_id == str(public_id)
            yield after + 1, {"type": "done"}

        app = FastAPI()
        app.include_router(chat.router)
        app.include_router(sessions.router)
        app.include_router(repository_catalog.router)
        app.include_router(repo.router)
        app.state.database = db
        app.state.settings = settings
        app.state.manager = SimpleNamespace(settings_for=lambda _: settings)
        app.state.session_cache = MemorySessionCache()
        settings.verify_repo_access = False
        cached_status = AsyncMock(return_value=repo.RepoSyncResult(
            cloned=False, cloned_now=False, default_branch="", branches=[], git="git",
        ))
        monkeypatch.setattr(repo, "_status", cached_status)
        app.state.runs = SimpleNamespace(is_running=AsyncMock(return_value=True), subscribe=subscribe)

        @app.middleware("http")
        async def bind_user(request: Request, call_next):
            request.state.auth_user = SimpleNamespace(
                id=int(request.headers["x-user"]), role=request.headers.get("x-role", "member"),
            )
            return await call_next(request)

        owner = {"x-user": "1"}
        other = {"x-user": "2"}
        admin = {**other, "x-role": "admin"}
        base = f"/sessions/{public_id}"
        stream = f"/chat/{public_id}/stream"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            repository_url = f"{base}/repositories"
            initial = (await client.get(repository_url, headers=owner)).json()
            assert len(initial) == 1 and initial[0]["full_name"] == "owner/repo"
            assert (await client.get(f"{base}/repo", headers=owner)).status_code == 422
            assert (await client.get(f"{base}/repo?repo_id={initial[0]['id']}", headers=owner)).status_code == 200
            registered = await client.post("/me/repositories", headers=owner, json={
                "url": "https://github.com/owner/frontend.git",
            })
            assert registered.status_code == 201
            binding = {"repository_id": registered.json()["repository_id"]}
            assert (await client.post(repository_url, headers=other, json=binding)).status_code == 404
            added = await client.post(repository_url, headers=owner, json=binding)
            assert added.status_code == 201, added.text
            repositories = added.json()
            assert repositories[0] == initial[0]
            assert repositories[1]["full_name"] == "owner/frontend"
            assert repositories[1]["checkout_subdir"] == f"repos/repo-{repositories[1]['repository_id']}"
            assert (await client.post(repository_url, headers=owner, json=binding)).status_code == 409
            assert (await client.get(repository_url, headers=owner)).json() == repositories
            worker = await load_worker_session(
                settings=settings, database=db, cache=app.state.session_cache, public_id=str(public_id),
            )
            assert [repo.full_name for repo in worker.repositories.values()] == [
                item["full_name"] for item in repositories
            ]
            assert (await client.get(f"{base}/repo", headers=owner)).status_code == 422
            assert (await client.get(f"{base}/repo?repo_id={repositories[1]['id']}", headers=owner)).status_code == 200
            assert cached_status.await_args.args[1].repo == "frontend"
            assert (await client.get(f"{base}/repo?repo_id=999999", headers=owner)).status_code == 404
            assert (await client.get(f"{base}/repo?repo_id={repositories[1]['id']}", headers=other)).status_code == 404
            assert (await client.get("/sessions", headers=other)).json() == []
            assert (await client.get("/sessions?all_users=true", headers=other)).status_code == 403
            listing = (await client.get("/sessions?all_users=true", headers=admin)).json()
            assert listing[0]["read_only"] and listing[0]["user_id"] == 1
            assert not (await client.get(base, headers=owner)).json()["read_only"]
            assert (await client.get(base, headers=admin)).json()["read_only"]
            records = await client.get(f"{base}/records", headers=admin)
            assert records.status_code == 200
            assert records.json()["items"][0]["created_at"] == "2026-12-05T10:30:00Z"
            assert (await client.get(stream, headers=other)).status_code == 404
            assert '"type": "done"' in (await client.get(stream, headers=admin)).text
            assert (await client.post(f"{base}/workspace", headers=admin)).status_code == 404
            assert (await client.post(f"{base}/cancel", headers=admin)).status_code == 404
            assert (await client.delete(base, headers=admin)).status_code == 404
            blocked = await client.post(f"/chat/{public_id}", headers=admin, json={"message": "hi"})
            assert blocked.status_code == 404

            rename_url = f"{base}/title"
            for invalid in ("", "2ops", "有空格", "has space", "ops\n"):
                response = await client.patch(rename_url, headers=owner, json={"title": invalid})
                assert response.status_code == 422
            for read_only in (other, admin):
                response = await client.patch(rename_url, headers=read_only, json={"title": "ops-2"})
                assert response.status_code == 404
            response = await client.patch(rename_url, headers=owner, json={"title": "_Ops-2"})
            assert response.status_code == 200
            assert response.json() == {"title": "_Ops-2"}
            assert (await client.get(base, headers=owner)).json()["title"] == "_Ops-2"
            assert (await client.get("/sessions", headers=owner)).json()[0]["title"] == "_Ops-2"
    finally:
        await db.dispose()
