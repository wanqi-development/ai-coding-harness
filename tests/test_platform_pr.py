"""Platform API calls must not depend on a physical checkout."""

from dataclasses import replace

import pytest

from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.server.pull_tracking import resolve_pull_repository
from tests.test_work_tasks import _database


async def add_repo(db, platform, name="repo"):
    async with db.session() as sql:
        await add_binding(sql, session_id=db.owner.db_id, platform=platform, owner="owner",
                          name=name, url=f"https://{platform}.com/owner/{name}")
        db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
    return next(b.id for b in db.owner.repositories.values() if b.platform == platform and b.name == name)


async def test_platform_binding_is_local_to_the_call(tmp_path):
    async with _database(tmp_path) as (db, _):
        a = db.binding_id
        b = await add_repo(db, "github")
        session = db.owner.for_repository(a)
        for source in (None, "OWNER/repo", "owner/repo/pull/7"):
            with pytest.raises(BindingError) as err:
                await resolve_pull_repository(db, session, None, source)
            assert err.value.code == "REPOSITORY_REQUIRED"
        url = "https://github.com/Owner/Repo/pull/7"
        scoped, number = await resolve_pull_repository(db, session, None, url)
        assert scoped.target_binding.id == b and number == 7
        assert session.target_binding.id == a
        scoped, number = await resolve_pull_repository(db, session, a, "owner/repo.git")
        assert scoped.target_binding.id == a and number is None
        for key, source in ((a, url), (b, "owner/other"), (999, None), (a, "owner/repo/pulls/0")):
            with pytest.raises(BindingError):
                await resolve_pull_repository(db, session, key, source)
        for invalid in (replace(session, user_id=999), replace(session, db_id=999)):
            with pytest.raises(BindingError):
                await resolve_pull_repository(db, invalid, a)
