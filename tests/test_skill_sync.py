import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ModelRequest
from langgraph.errors import GraphInterrupt
from langgraph.runtime import Runtime

from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.middleware.skill_sync import SkillSyncMiddleware
from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.core.skill_spec import SkillPackage
from ai_coding_harness.db.dao import skills
from ai_coding_harness.sandbox import skill_sync
from ai_coding_harness.sandbox.skill_sync import SkillManifest, SkillSynchronizer
from tests.turn_context import turn_context


def _manifest(version_id, name):
    return SkillManifest.published(
        "/skills", version_id=version_id, name=name, digest=name, paths=("SKILL.md",),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [{}, {"0": "missing_files", "1": "marker"}])
async def test_batch_sync_only_loads_stale_packages(monkeypatch, stale, caplog):
    first = _manifest(11, "first")
    second = SkillManifest.draft(
        "session", version_id=22, name="second", revision=3, digest="saved", paths=("SKILL.md",),
    )
    first_package = SkillPackage(document="---\nname: first\ndescription: Example\n---\nSkill instructions.\n")
    second_package = SkillPackage(document="---\nname: second\ndescription: Example\n---\nSkill instructions.\n")
    database = object()
    load = AsyncMock(return_value={22: second_package})
    monkeypatch.setattr(skill_sync, "load_packages", load)
    sandbox = SimpleNamespace(
        write_file=AsyncMock(),
        run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout=json.dumps([stale, []]))),
    )

    with caplog.at_level("INFO", logger=skill_sync.__name__):
        result = await SkillSynchronizer(database, sandbox, "/skills").sync(
            [first, first, second], packages={11: first_package},
        )
    assert "total=2" in caplog.text
    assert f"cached={2 - len(stale)} installed={len(stale)}" in caplog.text

    sandbox.run.assert_awaited_once()
    entries, cleanup = json.loads(sandbox.write_file.await_args_list[0].args[1])
    assert [entry[1] for entry in entries] == [first.directory, second.directory]
    assert cleanup == []
    if not stale:
        load.assert_not_awaited()
        assert result.cached == {first, second}
        assert not result.installed
        assert sandbox.write_file.await_count == 1
    else:
        load.assert_awaited_once_with(database, {22})
        assert result.installed == {first, second}
        assert result.packages == {11: first_package, 22: second_package}
        writes = [call.args[:2] for call in sandbox.write_file.await_args_list[1:]]
        assert writes[0] == (first.ready_path, "")
        assert writes[2] == (first.ready_path, first.ready_value)
        assert writes[-1] == (second.ready_path, second.ready_value)


@pytest.mark.asyncio
async def test_failed_package_write_does_not_restore_ready_marker(monkeypatch):
    manifest = _manifest(11, "first")
    package = SkillPackage(document="---\nname: first\ndescription: Example\n---\nSkill instructions.\n")
    write_file = AsyncMock(side_effect=[None, None, RuntimeError("write interrupted")])
    sandbox = SimpleNamespace(
        write_file=write_file,
        run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout='[{"0":"missing_files"},[]]')),
    )
    with pytest.raises(RuntimeError, match="write interrupted"):
        await SkillSynchronizer(None, sandbox, "/skills").sync([manifest], packages={11: package})

    assert write_file.await_count == 3
    assert write_file.await_args_list[1].args == (manifest.ready_path, "")


@pytest.mark.asyncio
@pytest.mark.parametrize(("include_drafts", "actor_id"), [(True, 3), (True, 4), (False, 3)])
async def test_workspace_combines_only_session_owner_drafts(monkeypatch, include_drafts, actor_id):
    from ai_coding_harness.session.skill_drafts import sync_skill_workspace

    session = SimpleNamespace(db_id=12, public_id="session", user_id=3)
    published = SimpleNamespace(
        id=11, name="first", digest="abc", description="Read first", session_id=None, user_id=None,
    )
    draft = SimpleNamespace(id=22, name="second", digest="def", revision=1)
    drafts = AsyncMock(return_value=[(draft, ["SKILL.md"])])
    monkeypatch.setattr(skills, "published_manifests", AsyncMock(return_value=[
        skills.PublishedManifest(published, ("qa",), ("SKILL.md",)),
    ]))
    monkeypatch.setattr(skills, "draft_manifests", drafts)
    sandbox = SimpleNamespace(
        write_file=AsyncMock(), run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout="[{},[]]")),
    )
    snapshot = await sync_skill_workspace(
        None, sandbox, session, actor_id, published_root="/skills", include_drafts=include_drafts,
    )
    sandbox.run.assert_awaited_once()
    entries, _ = json.loads(sandbox.write_file.call_args.args[1])
    assert entries[0][1] == "/skills/_platform/abc/first"
    if include_drafts and actor_id == session.user_id:
        drafts.assert_awaited_once_with(None, session_id=12, user_id=3)
        assert entries[1][1].endswith("/drafts/session/second")
    else:
        drafts.assert_not_awaited()
        assert len(entries) == 1
    assert snapshot.versions == {("qa", "first"): 11}


@pytest.mark.asyncio
async def test_recreated_sandbox_installs_exact_published_versions(monkeypatch):
    snapshot = SkillSnapshot.restore(json.loads(json.dumps(SkillSnapshot(
        catalog={"coder": [{"name": "first"}]},
        versions={("coder", "first"): 11}, published_versions={11, 22}, initialized=True,
    ).checkpoint())))
    versions = [
        skills.PublishedManifest(
            SimpleNamespace(id=version_id, name=name, digest=digest), (), ("SKILL.md",),
        )
        for version_id, name, digest in [(11, "first", "old"), (22, "second", "unpinned-role")]
    ]
    query = AsyncMock(return_value=versions)
    monkeypatch.setattr(skills, "published_manifests", query)
    packages = {
        version_id: SkillPackage(document=f"---\nname: {name}\ndescription: Example\n---\nSkill instructions.\n")
        for version_id, name in [(11, "first"), (22, "second")]
    }
    load = AsyncMock(return_value=packages)
    monkeypatch.setattr(skill_sync, "load_packages", load)
    sandbox = SimpleNamespace(
        write_file=AsyncMock(),
        run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout='[{"0":"marker","1":"marker"},[]]')),
    )
    assert not snapshot.initialized
    turn = turn_context(session=SimpleNamespace(db_id=12, request_actor_id=None))
    turn.runtime.sandbox = sandbox
    turn.skills = snapshot
    middleware = SkillSyncMiddleware(None, "/skills")
    await middleware.ensure_synced(turn, resume=True)
    await middleware.abefore_agent({}, Runtime(context=turn))

    query.assert_awaited_once_with(None, version_ids={11, 22})
    load.assert_awaited_once_with(None, {11, 22}, skip_invalid=True)
    sandbox.run.assert_awaited_once()
    assert snapshot.packages == packages
    assert snapshot.versions == {("coder", "first"): 11}
    assert snapshot.catalog == {"coder": [{"name": "first"}]}
    assert "/skills/_platform/old/first/SKILL.md" in [
        call.args[0] for call in sandbox.write_file.await_args_list
    ]


def _runtime():
    session = SimpleNamespace(public_id="work", db_id=42, user_id=3, request_actor_id=3)
    turn = turn_context(session=session)
    turn.runtime.sandbox = SimpleNamespace(
        write_file=AsyncMock(), run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout="[{},[]]")),
    )
    return Runtime(context=turn)


def _publication(version_id, name, role):
    version = SimpleNamespace(
        id=version_id, name=name, description=name, digest=name, session_id=42, user_id=3, revision=1,
    )
    return skills.PublishedManifest(version, (role,), ("SKILL.md",))


@pytest.mark.asyncio
async def test_main_graphs_share_one_batch_and_only_expose_assigned_skills(monkeypatch):
    runtime = _runtime()
    publications = AsyncMock(return_value=[_publication(1, "read", "qa"), _publication(2, "build", "coder")])
    draft = SimpleNamespace(id=3, name="draft", digest="pending", revision=1)
    drafts = AsyncMock(return_value=[(draft, ["SKILL.md"])])
    monkeypatch.setattr(skills, "published_manifests", publications)
    monkeypatch.setattr(skills, "draft_manifests", drafts)
    main = SkillSyncMiddleware(None, "/skills")
    handoff = SkillSyncMiddleware(None, "/skills")
    await asyncio.gather(main.abefore_agent({}, runtime), handoff.abefore_agent({}, runtime))
    await handoff.abefore_agent({}, runtime)

    publications.assert_awaited_once_with(None)
    drafts.assert_awaited_once_with(None, session_id=42, user_id=3)
    sandbox = runtime.context.runtime.sandbox
    sandbox.run.assert_awaited_once()
    entries, _ = json.loads(sandbox.write_file.call_args.args[1])
    assert len(entries) == 3 and entries[-1][1].endswith("/drafts/work/draft")
    for role, expected in [("qa", ["read"]), ("coder", ["build"]), ("planner", [])]:
        state = await RoleSkillsMiddleware(None, "/skills", role, database=None).abefore_agent({}, runtime, {})
        assert [item["name"] for item in state["skills_metadata"]] == expected


@pytest.mark.asyncio
async def test_partial_sync_skips_failed_skill_without_cleaning_its_draft(monkeypatch, caplog):
    runtime = _runtime()
    sandbox = runtime.context.runtime.sandbox
    sandbox.run.return_value.stdout = '[{"0":"marker","1":"marker"},[0,1]]'
    monkeypatch.setattr(skills, "published_manifests", AsyncMock(return_value=[
        _publication(1, "broken", "qa"), _publication(2, "working", "qa"), _publication(3, "cached", "qa"),
    ]))
    monkeypatch.setattr(skills, "draft_manifests", AsyncMock(return_value=[]))
    monkeypatch.setattr(skill_sync, "load_packages", AsyncMock(return_value={1: object(), 2: object()}))
    monkeypatch.setattr(skill_sync, "write_package", AsyncMock(side_effect=[OSError("disk error"), None]))
    clear = AsyncMock()
    monkeypatch.setattr(skill_sync, "clear_published_draft", clear)
    await SkillSyncMiddleware(None, "/skills").abefore_agent({}, runtime)

    snapshot = runtime.context.skills
    assert snapshot.published_versions == {2, 3}
    assert set(snapshot.packages) == {2}
    assert [item["name"] for item in snapshot.catalog["qa"]] == ["working", "cached"]
    assert ("qa", "broken") not in snapshot.versions
    clear.assert_awaited_once()
    assert clear.await_args.args[1].endswith("/working")
    assert "disk error" in caplog.text


@pytest.mark.asyncio
async def test_resume_failure_clears_stale_checkpoint_prompt_and_does_not_retry(monkeypatch, caplog):
    runtime = _runtime()
    turn = runtime.context
    old = [{"name": "removed"}]
    turn.skills = SkillSnapshot(catalog={"qa": old}, versions={("qa", "removed"): 9})
    query = AsyncMock(side_effect=OSError("database unavailable"))
    monkeypatch.setattr(skills, "published_manifests", query)
    main = SkillSyncMiddleware(None, "/skills")
    await main.ensure_synced(turn, resume=True)
    await main.abefore_agent({}, runtime)
    query.assert_awaited_once_with(None, version_ids={9})
    assert any(record.exc_info and "Skill 同步失败" in record.message for record in caplog.records)
    assert not turn.skills.versions and turn.skills.initialized
    request = ModelRequest(model=None, messages=[], runtime=runtime, state={"skills_metadata": old})
    prompt = RoleSkillsMiddleware(None, "/skills", "qa", database=None).modify_request(request).system_message.text
    assert "当前没有可用技能" in prompt and "removed" not in prompt


@pytest.mark.asyncio
async def test_resume_empty_snapshot_only_restores_drafts(monkeypatch):
    runtime = _runtime()
    query = AsyncMock()
    drafts = AsyncMock(return_value=[(SimpleNamespace(id=3, name="draft", digest="x", revision=2), ["SKILL.md"])])
    monkeypatch.setattr(skills, "published_manifests", query)
    monkeypatch.setattr(skills, "draft_manifests", drafts)
    await SkillSyncMiddleware(None, "/skills").ensure_synced(runtime.context, resume=True)
    query.assert_not_awaited()
    drafts.assert_awaited_once_with(None, session_id=42, user_id=3)
    runtime.context.runtime.sandbox.run.assert_awaited_once()
    assert not runtime.context.skills.published_versions


@pytest.mark.asyncio
async def test_graph_without_sandbox_does_not_query_skills(monkeypatch):
    query = AsyncMock()
    monkeypatch.setattr(skills, "published_manifests", query)
    turn = turn_context()
    await SkillSyncMiddleware(None, "/skills").abefore_agent({}, Runtime(context=turn))
    query.assert_not_awaited()
    assert not turn.skills.initialized


@pytest.mark.asyncio
async def test_sync_does_not_swallow_graph_interrupt(monkeypatch):
    runtime = _runtime()
    monkeypatch.setattr(skills, "published_manifests", AsyncMock(side_effect=GraphInterrupt()))
    with pytest.raises(GraphInterrupt):
        await SkillSyncMiddleware(None, "/skills").abefore_agent({}, runtime)
    assert not runtime.context.skills.initialized
