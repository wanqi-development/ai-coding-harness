"""Read-only graph inputs using real Git objects and the shared sandbox fixture."""

import json

import pytest

from ai_coding_harness.server.memory_evidence import EvidenceReader
from ai_coding_harness.server.memory_increment import change_materials
from tests.test_memory_initialization import env  # noqa: F401
from tests.test_memory_refresh import repo  # noqa: F401


async def test_exploration_is_pinned_bounded_and_redacted(repo):  # noqa: F811
    root = repo.root
    (root / "src").mkdir()
    (root / "big.py").write_text(("x" * 5000 + "\n") * 900 + "late_hit()", encoding="utf-8")
    (root / "src/entry.py").write_text("entry()\n", encoding="utf-8")
    (root / "secret.py").write_text("hidden()", encoding="utf-8")
    (root / "generated.py").write_text("# @generated\nhidden()", encoding="utf-8")
    (root / "binary.py").write_bytes(b"hidden()\0")
    sha = repo.commit("测试\n" * 9000 + "needle private-example\nlast()\n")
    repo.commit("new_worktree()")
    reader = await EvidenceReader.open(
        repo.runtime.sandbox, repo.session.target_binding.checkout_subdir, sha, ("private-example",),
    )

    async def run(action, **kwargs):
        return await reader.execute(json.dumps({"action": action, **kwargs}))

    assert (await run("list_directory", path="src"))["items"] == ["src/entry.py"]
    assert (await run("search_paths", query="entry", limit=2))["items"] == ["src/entry.py"]
    result = await run("read_file", path="app.py", start_line=9001, end_line=9002)
    assert result["commit"] == sha and not result["incomplete"]
    late = await run("read_file", path="big.py", start_line=901, end_line=901)
    assert late["items"] == [{"path": "big.py", "line": 901, "text": "late_hit()"}]
    assert not late["incomplete"]
    assert [hit["line"] for hit in result["items"]] == [9001, 9002]
    assert "private-example" not in str(result)
    assert (await run("search_code", query="needle", limit=1))["items"] == result["items"][:1]
    assert not (await run("search_code", query="hidden", limit=1))["items"]
    assert not (await run("search_code", query="$(echo needle)", limit=1))["items"]
    assert (await run("read_file", path="app.py", start_line=1, end_line=9000))["incomplete"]
    for path in ("../app.py", "secret.py", "generated.py", "binary.py"):
        with pytest.raises(ValueError):
            await run("read_file", path=path, start_line=1, end_line=2)
    with pytest.raises(ValueError):
        await run("search_code", query="private-example", limit=1)
    repo.model.ainvoke.assert_not_awaited()


async def test_materials_group_by_commit_and_track_renames(repo):  # noqa: F811
    (repo.root / "old.py").write_text("move_me()", encoding="utf-8")
    (repo.root / "gone.py").write_text("gone()", encoding="utf-8")
    base = repo.commit("before()")
    repo.git("mv", "old.py", "moved.py")
    repo.git("rm", "gone.py")
    (repo.root / "added.py").write_text("new()", encoding="utf-8")
    (repo.root / "secret.py").write_text("never_send()", encoding="utf-8")
    sha = repo.commit("after('private-example')")
    sandbox, directory = repo.runtime.sandbox, repo.session.target_binding.checkout_subdir
    result = await change_materials(sandbox, directory, sha, [sha, base, base], ("private-example",))
    assert len(result) == 2 and result[sha].complete and not result[sha].paths
    delta = result[base]
    assert delta.ancestor and delta.complete
    assert delta.paths == {"old.py", "moved.py", "app.py", "gone.py", "added.py"}
    assert delta.changes["moved.py"]["old_path"] == "old.py"
    assert delta.changes["added.py"]["action"] == "add"
    assert delta.changes["gone.py"]["action"] == "delete"
    assert "private-example" not in str(delta) and "after" in delta.changes["app.py"]["text"]
    reverse = await change_materials(sandbox, directory, base, [sha], ())
    assert not reverse[sha].complete and not reverse[sha].ancestor
    large = repo.commit("x" * 10000)
    partial = await change_materials(sandbox, directory, large, [sha], ())
    assert partial[sha].paths == {"app.py"} and not partial[sha].complete
    assert "text" not in partial[sha].changes["app.py"]
