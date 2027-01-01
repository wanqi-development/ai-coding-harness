"""One shared repository through the model, manual tool and HTTP panel across two sessions."""

from types import SimpleNamespace
from uuid import uuid4

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.session.context import Session
from tests.memory_generation import publications
from tests.test_manual_memory import refresh, tools, unbound
from tests.test_memory_initialization import env, reply  # noqa: F401
from tests.test_memory_refresh import EMPTY, repo  # noqa: F401
from tests.test_memory_route import panel  # noqa: F401
from tests.turn_context import tool_config


async def test_shared_refresh_lifecycle(repo, panel):  # noqa: F811
    async with repo.db.session() as db:
        other = Session.from_row(await dao.create_session(db, public_id=uuid4(), user_id=repo.user_id))
        for owner in ("OWNER", "another"):
            await add_binding(db, session_id=other.db_id, platform="gitee", owner=owner, name="REPO",
                              url=f"https://gitee.com/{owner}/REPO")
        other.repositories = repository_index(await list_bindings(db, other.db_id))
    shared, untouched = sorted(other.repositories.values(), key=lambda b: b.repository_id != repo.rid)
    assert shared.repository_id == repo.rid and shared.id != repo.db.binding_id
    second = SimpleNamespace(session=other, runtime=repo.runtime)
    url = f"/sessions/{other.public_id}/memory"

    async def read(binding):
        result = await panel.get(url, params={"session_repo_id": binding.id})
        assert result.status_code == 200
        return result.json()

    async def automatic(turn):
        return await repo.service.refresh_changed(
            *turn.base_workspace, "qa", turn=turn, on_publish=turn.events.memory_changed,
        )

    def published_once(turn):
        event, = publications(turn)
        assert event["type"] == "memory_changed" and event["repository_id"] == repo.rid
        return event["change_id"]

    first = unbound(repo)
    assert (await read(shared))["status"] == "empty"
    assert await automatic(first) == {repo.rid: "idle"}
    repo.model.ainvoke.assert_not_called()
    reader = tools(repo, first.session, first.runtime)["read_repo_memory"]
    assert "Python" in await reader.ainvoke({"path": "index"}, config=tool_config(first))
    initial_event = published_once(first)
    assert (await read(shared))["commit_sha"] == repo.old
    assert (await refresh(repo, first))["reused"] and not publications(first)
    repo.model.ainvoke.assert_awaited_once()

    # Advance the target directly, with an unrelated dirty worktree change after the commit.
    target = repo.commit("login_v2()")
    (repo.root / "app.py").write_text("unpublished_worktree_change()", encoding="utf-8")
    repo.model.ainvoke.side_effect = RuntimeError("private model error")
    failed = unbound(second)
    assert await automatic(failed) == {repo.rid: "unavailable", untouched.repository_id: "idle"}
    repeated = await refresh(repo, failed, session_repo_id=shared.id, force_rebuild=True)
    assert repeated["details"]["reused"] and repeated["details"]["stage"] == "revise"
    stale = (await panel.get(repo.url)).json()
    assert stale["status"] == "stale" and stale["commit_sha"] == repo.old and "Python" in stale["content"]
    assert not publications(failed) and repo.model.ainvoke.await_count == 2

    repo.model.ainvoke.side_effect = None
    repo.model.ainvoke.return_value = reply(EMPTY)
    new = unbound(second)
    assert await automatic(new) == {repo.rid: "ready", untouched.repository_id: "idle"}
    assert published_once(new) != initial_event
    assert (await refresh(repo, new, session_repo_id=shared.id))["reused"] and not publications(new)
    assert "unpublished_worktree_change" not in repo.model.ainvoke.await_args.args[0][1].content
    assert (await panel.get(repo.url)).json()["commit_sha"] == (await read(shared))["commit_sha"] == target
    assert (await read(untouched))["status"] == "empty"
    assert repo.model.ainvoke.await_count == 3
    assert (repo.root / "app.py").read_text(encoding="utf-8") == "unpublished_worktree_change()"
