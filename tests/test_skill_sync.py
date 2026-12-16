import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.core.skill_spec import SkillPackage
from ai_coding_harness.sandbox import skill_sync
from ai_coding_harness.sandbox.skill_sync import SkillManifest, SkillSynchronizer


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
    from ai_coding_harness.db.dao import skills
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
    from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
    from ai_coding_harness.db.dao import skills
    from ai_coding_harness.session.skill_drafts import restore_published_skills

    snapshot = SkillSnapshot.restore(json.loads(json.dumps(SkillSnapshot(
        versions={("coder", "first"): 11}, published_versions={11, 22},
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
    await restore_published_skills(None, sandbox, "/skills", snapshot)

    query.assert_awaited_once_with(None, version_ids={11, 22})
    load.assert_awaited_once_with(None, {11, 22})
    sandbox.run.assert_awaited_once()
    assert snapshot.packages == packages
    assert snapshot.versions == {("coder", "first"): 11}
    assert "/skills/_platform/old/first/SKILL.md" in [
        call.args[0] for call in sandbox.write_file.await_args_list
    ]
