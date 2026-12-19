"""Session creation, independent of a live PostgreSQL server."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from ai_coding_harness.api.routes import sessions as routes
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding
from ai_coding_harness.server import session_loader
from ai_coding_harness.session import context, manager
from ai_coding_harness.session.session_cache import MemorySessionCache
from ai_coding_harness.tools.repo_access import RepoAccessError

BACKEND = "https://github.com/team/backend"
WEB = "https://github.com/team/web"


@pytest.fixture
def service(monkeypatch):
    rows, bindings = {}, {}

    @asynccontextmanager
    async def transaction():
        yield None

    async def create(db, *, public_id, user_id):
        row = SimpleNamespace(
            id=len(rows) + 1, public_id=public_id, user_id=user_id, status="active", title=None,
        )
        rows[public_id] = row
        bindings[row.id] = []
        await asyncio.sleep(0)
        return row

    async def bind(db, *, session_id, platform, owner, name, url):
        key = session_id * 100 + len(bindings[session_id]) + 1
        bindings[session_id].append(RepositoryBinding(key, key, url, platform, owner.lower(), name.lower()))

    async def load(db, session_id):
        return tuple(bindings[session_id])

    async def find(db, *, public_id):
        return rows[public_id]

    monkeypatch.setattr(dao, "create_session", create)
    monkeypatch.setattr(dao, "get_session_by_public_id", find)
    monkeypatch.setattr(manager, "add_binding", bind)
    monkeypatch.setattr(manager, "list_bindings", load)
    monkeypatch.setattr(context, "list_bindings", load)
    instance = object.__new__(manager.SessionManager)
    instance._db = SimpleNamespace(session=transaction, rows=rows)
    instance._settings = Settings(_env_file=None, verify_repo_access=False)
    return instance


async def test_same_repo_concurrent_sessions_are_independent(service):
    a, b = await asyncio.gather(service.create_session([BACKEND]), service.create_session([BACKEND]))
    assert a.session.public_id != b.session.public_id
    (first,) = a.session.repositories.values()
    (second,) = b.session.repositories.values()
    assert first.id != second.id
    assert first.url == second.url == BACKEND
    assert a.session.repo is b.session.repo is None


async def test_worker_loads_existing_title_from_database(service):
    created = await service.create_session([BACKEND])
    assert created.session.title is None
    row = service._db.rows[UUID(created.session.public_id)]
    row.title = "已有标题"
    session = await session_loader.load_worker_session(
        settings=service._settings, database=service._db, cache=None,
        public_id=created.session.public_id,
    )
    assert session is not None and session.title == row.title


@pytest.mark.parametrize("urls", [[WEB, BACKEND], [BACKEND, WEB]])
async def test_no_implicit_target_before_or_after_worker_reload(service, urls):
    created = await service.create_session(urls)
    cache = MemorySessionCache()
    for attempt in range(2):
        session = await session_loader.load_worker_session(
            settings=service._settings, database=service._db, cache=cache, public_id=created.session.public_id,
        )
        assert session is not None and session.repo is None and not session.repo_url
        assert {item.url for item in session.repositories.values()} == {WEB, BACKEND}
        with pytest.raises(ValueError, match="明确指定"):
            session.get_repository()
        target = next(item for item in session.repositories.values() if item.url == WEB)
        assert session.get_repository(target.id).name == "web"
        assert await cache.get(session.public_id) is not None


@pytest.mark.parametrize("urls", [[], BACKEND, [BACKEND, "https://github.com/TEAM/Backend.git"]])
async def test_invalid_list_creates_nothing(service, urls):
    with pytest.raises(ValueError):
        await service.create_session(urls)
    assert not service._db.rows


async def test_denied_repository_prevents_session_creation(service, monkeypatch):
    checked = []

    async def verify(settings, spec):
        checked.append(spec.web_url)
        if spec.web_url == WEB:
            raise RepoAccessError("denied")

    service._settings = Settings(_env_file=None, verify_repo_access=True)
    monkeypatch.setattr(manager, "verify_repo_access", verify)
    with pytest.raises(RepoAccessError):
        await service.create_session([BACKEND, WEB])
    assert checked == [BACKEND, WEB]
    assert not service._db.rows


async def test_create_route_accepts_only_lists_and_provisions_every_time(service, monkeypatch):
    async def urls(request, ids):
        return [{1: BACKEND, 2: WEB}[key] for key in ids]

    monkeypatch.setattr(routes, "registered_urls", urls)
    service.start_provisioning = Mock()
    app = FastAPI()
    app.include_router(routes.router)
    app.state.manager = service
    app.state.session_cache = MemorySessionCache()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = {"repositories": [{"repository_id": 1}]}
        for invalid in ({}, {"repository_id": 1}, {"repositories": []}, {**body, "reuse_existing": True},
                        {**body, "additional_repositories": []}, {"repositories": [{"repository_id": 1}] * 22}):
            assert (await client.post("/sessions", json=invalid)).status_code == 422
        ids = set()
        for payload in (body, body, {"repositories": [{"repository_id": 1}, {"repository_id": 2}]}):
            response = await client.post("/sessions", json=payload)
            assert response.status_code == 200
            assert set(response.json()) == {"session_id", "workspace_status"}
            ids.add(response.json()["session_id"])
        assert len(ids) == service.start_provisioning.call_count == 3


async def test_repository_fields_and_panel_target_ignore_legacy_default(service):
    session = (await service.create_session([WEB, BACKEND])).session
    bindings = tuple(session.repositories.values())
    items = routes._repository_items(bindings)
    assert {item.full_name for item in items} == {"team/backend", "team/web"}
    with pytest.raises(routes.HTTPException) as missing:
        routes._target_repo(session, None)
    assert missing.value.status_code == 422
    for binding in bindings:
        assert routes._target_repo(session, binding.id).web_url == binding.url
    assert routes._repository_items(()) == []


async def test_target_is_request_local_and_not_cached(service):
    from ai_coding_harness.session.session_cache import SessionSnapshot

    session = (await service.create_session([BACKEND, WEB])).session
    api, ui = session.repositories.values()
    first = session.for_repository(api.id)
    second = first.for_repository(ui.id)
    assert first.repo_url == BACKEND and second.repo_url == WEB
    assert session.repo is None and session.repo_url == ""
    with pytest.raises(ValueError):
        session.for_repository(99999)
    cache = MemorySessionCache()
    await cache.put(SessionSnapshot.from_session(second))
    restored = await session_loader.load_worker_session(
        settings=service._settings, database=service._db, cache=cache, public_id=session.public_id,
    )
    assert restored.repo is None and restored.repositories == session.repositories
    assert restored.for_repository(api.id).repo.web_url == BACKEND


async def test_archived_worker_job_rejected_even_with_cached_session(service):
    from ai_coding_harness.session.session_cache import SessionSnapshot

    session = (await service.create_session([BACKEND])).session
    cache = MemorySessionCache()
    await cache.put_if_absent(SessionSnapshot.from_session(session))
    service._db.rows[UUID(session.public_id)].status = "archived"
    assert await session_loader.load_worker_session(
        settings=service._settings, database=service._db, cache=cache, public_id=session.public_id,
    ) is None
