from types import SimpleNamespace as Row
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.server import workspace_handoff as handoff
from ai_coding_harness.server.session_archive import ArchiveConflict


@pytest.mark.parametrize("options", [
    {"sandbox_volume_enabled": False},
    {"sandbox_volume_enabled": True, "sandbox_volume_backend": "pvc", "sandbox_volume_delete_on_termination": True},
])
def test_handoff_requires_persistent_volume(options):
    with pytest.raises(ArchiveConflict):
        handoff.validate_handoff(Settings(_env_file=None, **options), Row(workspace_id="ws", workspace_status="ready"))


async def test_handoff_maps_reordered_repositories_and_keeps_delivered_stage(monkeypatch):
    def binding(key, repo, name):
        return Row(id=key, repository_id=repo, platform="github", owner="org", name=name)

    source = Row(id=1, user_id=7, status="archived", workspace_id="ws", title="title")
    entry = Row(session_id=1, successor_session_id=None)
    child = Row(id=2)
    monkeypatch.setattr(handoff, "create_context_branch", AsyncMock(return_value=child))
    monkeypatch.setattr(handoff, "list_bindings", AsyncMock(side_effect=[
        [binding(10, 100, "api"), binding(11, 101, "web")],
        [binding(20, 101, "web"), binding(21, 100, "api")],
    ]))
    plan = Row(id=79, session_id=1)
    link, step, checkout = (Row(session_repo_id=k) for k in (10, 11, 10))
    common = dict(user_id=7, session_id=1, plan_id=79, git_platform="github", owner="org")
    task = Row(id=4, session_repo_id=10, repo="api", **common)
    done = Row(id=5, session_repo_id=11, repo="web", status="completed", **common)
    db = AsyncMock()
    db.scalars.side_effect = [[plan], [link], [step], [checkout], [task, done]]
    assert await handoff.transfer_workspace(db, source, entry, [], [task]) is child
    assert child.workspace_id == "ws"
    assert entry.successor_session_id == plan.session_id == task.session_id == done.session_id == 2
    assert task.session_repo_id == link.session_repo_id == checkout.session_repo_id == 21
    assert done.session_repo_id == step.session_repo_id == 20
    assert done.status == "completed" and task.plan_id == 79
    with pytest.raises(ArchiveConflict):
        await handoff.transfer_workspace(db, source, entry, [], [task])
    handoff.create_context_branch.assert_awaited_once()


async def test_repeated_archive_returns_existing_successor(monkeypatch):
    from contextlib import asynccontextmanager
    from uuid import uuid4
    from ai_coding_harness.api.routes import sessions

    @asynccontextmanager
    async def mutation(*args):
        yield AsyncMock()

    source = Row(public_id=uuid4(), status="archived")
    result = Row(successor_session_id=str(uuid4()))
    monkeypatch.setattr(sessions, "session_mutation", mutation)
    monkeypatch.setattr(sessions, "_archive_source", AsyncMock(return_value=source))
    monkeypatch.setattr(sessions, "get_archive", AsyncMock(return_value=result))
    transfer = AsyncMock()
    monkeypatch.setattr(sessions, "transfer_workspace", transfer)
    request = Row(app=Row(state=Row()))
    body = sessions.ArchiveRequest(continue_tasks_version="a" * 64)
    assert await sessions.archive_session(str(source.public_id), request, body) is result
    transfer.assert_not_awaited()
