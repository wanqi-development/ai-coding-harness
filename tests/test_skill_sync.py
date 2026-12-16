import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.core.skill_spec import SkillDraft
from ai_coding_harness.sandbox import skill_sync
from ai_coding_harness.sandbox.skill_sync import SkillManifest, SkillSynchronizer


def _manifest(version_id, name):
    return SkillManifest.published(
        "/skills", version_id=version_id, name=name, digest=name, paths=("SKILL.md",),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [{}, {"0": "missing_files", "1": "marker"}])
async def test_batch_sync_only_loads_stale_packages(monkeypatch, stale):
    first = _manifest(11, "first")
    second = SkillManifest.draft(
        "session", version_id=22, name="second", revision=3, digest="saved", paths=("SKILL.md",),
    )
    first_package = SkillDraft(document="---\nname: first\ndescription: Example\n---\nSkill instructions.\n")
    second_package = SkillDraft(document="---\nname: second\ndescription: Example\n---\nSkill instructions.\n")
    database = object()
    load = AsyncMock(return_value={22: second_package})
    monkeypatch.setattr(skill_sync, "load_packages", load)
    sandbox = SimpleNamespace(
        write_file=AsyncMock(),
        run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout=json.dumps([stale, []]))),
    )

    result = await SkillSynchronizer(database, sandbox, "/skills").sync(
        [first, first, second], packages={11: first_package},
    )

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
    package = SkillDraft(document="---\nname: first\ndescription: Example\n---\nSkill instructions.\n")
    write_file = AsyncMock(side_effect=[None, None, RuntimeError("write interrupted")])
    sandbox = SimpleNamespace(
        write_file=write_file,
        run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout='[{"0":"missing_files"},[]]')),
    )
    with pytest.raises(RuntimeError, match="write interrupted"):
        await SkillSynchronizer(None, sandbox, "/skills").sync([manifest], packages={11: package})

    assert write_file.await_count == 3
    assert write_file.await_args_list[1].args == (manifest.ready_path, "")
