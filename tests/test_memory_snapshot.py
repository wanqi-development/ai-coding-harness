"""Full snapshot selection, bounded reads and input budgets."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.server.memory_requests import ask, fits, input_limit
from ai_coding_harness.server.memory_snapshot import _select, read_snapshot
from tests.test_memory_initialization import env, reply  # noqa: F401
from tests.test_memory_refresh import repo  # noqa: F401


async def test_selection_visits_entire_tree_and_balances_directories():
    paths = [f"module{i // 100}/file{i}.py" for i in range(800)]
    seen = []

    async def choose(messages, config):
        assert config == {"callbacks": []}
        payload = json.loads(messages[1].content)
        group = payload["paths"]
        assert payload["limit"] < 80
        seen.extend(group)
        return reply({"paths": group[:payload["limit"]]})

    model = SimpleNamespace(ainvoke=choose)
    selected = await _select(model, paths)
    assert sorted(seen) == sorted(paths)
    assert len(set(selected)) == 80
    assert {path.partition("/")[0] for path in selected} == {f"module{i}" for i in range(8)}


async def test_full_snapshot_keeps_small_files_and_late_utf8_evidence(repo):  # noqa: F811
    for i in range(26):
        (repo.root / f"module-{i}.py").write_text("小文件" * 800, encoding="utf-8")
    (repo.root / "binary.py").write_bytes(b"binary\0code")
    (repo.root / "invalid.py").write_bytes(b"\xff")
    (repo.root / "generated.ts").write_text("// @generated\nexport const a=1", encoding="utf-8")
    (repo.root / "long.md").write_text("文" * 11000 + "后段", encoding="utf-8")
    sha = repo.commit("开头\n" + "操作说明\n" * 1000 + "def important():\n    return 42\n"
                      + "测试材料\n" * 2500 + "末尾 secret-example")
    snapshot = await read_snapshot(repo.runtime.sandbox, repo.session.target_binding.checkout_subdir,
                                   sha, repo.model, ("secret-example",))
    assert set(snapshot.paths) == set(snapshot.excerpts)
    assert len(snapshot.excerpts) == 28
    assert snapshot.excerpts["module-25.py"] == "小文件" * 800
    large = snapshot.excerpts["app.py"]
    assert all(text in large for text in ("L1: 开头", "omitted", "L1002: def important", "return 42", "末尾"))
    assert "secret-example" not in large
    assert "后段" in snapshot.excerpts["long.md"]
    assert all("�" not in data and len(data.encode()) <= 32768 for data in snapshot.excerpts.values())
    repo.model.ainvoke.assert_not_awaited()


async def test_serialized_budget_counts_escape_sequences_system_and_reserved_output():
    model = SimpleNamespace(profile={"max_input_tokens": 4096}, max_tokens=1500, ainvoke=AsyncMock())
    assert input_limit(model) == 2596
    assert input_limit(None) == 48_000
    assert fits(model, "指令", {"path": "app.py"})
    assert not fits(model, "指令", {"source": "\x01" * 1000})
    with pytest.raises(ValueError, match="预算"):
        await ask(model, "指令" * 1000, {"path": "app.py"})
    model.ainvoke.assert_not_awaited()
