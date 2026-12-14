from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI
from sqlalchemy import func, select

from ai_coding_harness.api.routes import command_environment, repository_catalog
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.command_environment import EnvironmentScope, environment_cipher
from ai_coding_harness.db.models import CommandEnvironmentVariable, RegisteredRepository, User
from tests.sqlite_database import SQLiteTestDatabase

SECRET = "synthetic-secret-54321"


@pytest.mark.asyncio
async def test_environment_configuration_is_encrypted_write_only_and_owner_scoped(tmp_path, caplog):
    settings = Settings(
        _env_file=None, command_env_encryption_key="19" * 32,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'env.sqlite3'}",
    )
    database = SQLiteTestDatabase(settings)
    await database.prepare()
    try:
        async with database.session() as db:
            db.add_all([User(id=1, username="alice"), User(id=2, username="bob")])
            await db.flush()
            session = await dao.create_session(db, public_id=uuid4(), user_id=1)
            session_path = f"/sessions/{session.public_id}/environment"
            db_id = session.id

        app = FastAPI()
        app.state.database = database
        app.state.settings = settings
        app.include_router(command_environment.router)
        app.include_router(repository_catalog.router)

        @app.middleware("http")
        async def authenticate(request, call_next):
            request.state.auth_user = SimpleNamespace(id=int(request.headers.get("x-test-user", "1")))
            return await call_next(request)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            value = {"value": SECRET, "description": "integration test"}
            name = "TEST_TOKEN"
            repo_path = "/me/repositories"
            registration = {"url": "https://github.com/team/backend"}
            caplog.set_level("INFO", logger=command_environment.__name__)

            bad = await client.post(repo_path, json={
                **registration, "environment": [{"name": "invalid-name", **value}],
            })
            assert bad.status_code == 422 and SECRET not in bad.text
            initial = {"name": name, **value}
            duplicate = await client.post(repo_path, json={**registration, "environment": [initial, initial]})
            assert duplicate.status_code == 422 and SECRET not in duplicate.text
            assert (await client.get(repo_path)).json() == []

            app.state.settings = Settings(_env_file=None, command_env_encryption_key="")
            unavailable = await client.post(repo_path, json={**registration, "environment": [initial]})
            assert unavailable.status_code == 503 and SECRET not in unavailable.text
            assert (await client.get(repo_path)).json() == []
            app.state.settings = settings

            created = await client.post(repo_path, json={**registration, "environment": [initial]})
            assert created.status_code == 201 and SECRET not in created.text
            assert created.json()["environment_count"] == 1
            repo_id = created.json()["repository_id"]
            repo_env = f"{repo_path}/{repo_id}/environment"
            repo_items = await client.get(repo_env)
            assert repo_items.status_code == 200 and SECRET not in repo_items.text
            assert repo_items.json()[0]["name"] == name
            assert set(repo_items.json()[0]) == {"name", "description", "updated_at"}
            assert (await client.get(repo_path)).json()[0]["environment_count"] == 1
            second_repo = await client.post(repo_path, json={"url": "https://github.com/team/frontend"})
            second_id = second_repo.json()["repository_id"]
            assert (await client.get(f"{repo_path}/{second_id}/environment")).json() == []

            assert (await client.put(f"{session_path}/{name}", json=value)).status_code == 200
            replaced = await client.put(f"{session_path}/{name}", json={"value": SECRET + "-replacement"})
            assert replaced.status_code == 200 and SECRET not in replaced.text
            assert len((await client.get(session_path)).json()) == 1
            invalid = await client.put(f"{session_path}/{name}", json={"value": {"nested": SECRET}})
            assert invalid.status_code == 422 and SECRET not in invalid.text
            invalid_null = await client.put(f"{session_path}/{name}", json={"value": f"{SECRET}\u0000"})
            assert invalid_null.status_code == 422 and SECRET not in invalid_null.text

            other_user = {"x-test-user": "2"}
            shared_identity = await client.post(repo_path, headers=other_user, json=registration)
            assert shared_identity.json()["repository_id"] == repo_id
            assert (await client.get(repo_env, headers=other_user)).json() == []
            assert (await client.get(session_path, headers=other_user)).status_code == 404
            assert (await client.put(f"{session_path}/{name}", headers=other_user, json=value)).status_code == 404
            assert (await client.delete(f"{repo_env}/{name}", headers=other_user)).status_code == 404

            model = CommandEnvironmentVariable
            async with database.session() as db:
                result = await db.execute(select(model.session_id, model.ciphertext).order_by(model.id))
                rows = dict(result.all())
                assert all(SECRET.encode() not in ciphertext for ciphertext in rows.values())
                cipher = environment_cipher(settings)
                encrypted = rows[db_id]
                aad = EnvironmentScope(user_id=1, session_id=db_id).associated_data(name)
                assert cipher.decrypt(encrypted[:12], encrypted[12:], aad).decode() == SECRET + "-replacement"
                with pytest.raises(InvalidTag):
                    wrong_scope = EnvironmentScope(user_id=1, repository_id=repo_id)
                    cipher.decrypt(encrypted[:12], encrypted[12:], wrong_scope.associated_data(name))
                assert await db.scalar(select(func.count()).select_from(RegisteredRepository)) == 3

            assert (await client.delete(f"{session_path}/{name}")).status_code == 204
            assert (await client.get(session_path)).json() == []
            assert (await client.delete(f"{repo_env}/{name}")).status_code == 204
            assert (await client.get(repo_path)).json()[0]["environment_count"] == 0
            assert "命令环境配置" in caplog.text and SECRET not in caplog.text
    finally:
        await database.dispose()
