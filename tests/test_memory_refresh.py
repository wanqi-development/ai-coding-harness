"""Incremental memory using real Git objects, PostgreSQL claims and a deterministic model."""

import asyncio
import json
import logging
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from langgraph.store.postgres.aio import AsyncPostgresStore
from sqlalchemy import select

from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE, memory_store_key
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import PullRequest, WorkTask
from ai_coding_harness.server import repository_memory
from ai_coding_harness.tools.gitee_client import GiteeClient
from ai_coding_harness.tools.github_client import GitHubClient
from tests.memory_generation import publications
from tests.postgres_database import postgres_dsn
from tests.test_manual_memory import refresh as manual_refresh
from tests.test_manual_memory import unbound
from tests.test_memory_initialization import (
    env,  # noqa: F401 - shared PostgreSQL fixture
    reply,
    response,
)
from tests.test_turn_pull_sync import github

EMPTY = {"upsert": [], "delete": []}


@pytest.fixture
async def repo(env, tmp_path, request, monkeypatch):  # noqa: F811 - pytest fixture
    git = shutil.which("git")
    if not git:
        pytest.skip("Git unavailable")
    git_sh = Path(git).resolve().parent.parent / "bin" / "sh.exe"
    shell = shutil.which("sh") or (str(git_sh) if git_sh.is_file() else None)
    if not shell:
        pytest.skip("POSIX shell unavailable")
    if getattr(request, "param", None) == "github":
        binding = await github(env.db)
        env.session = env.db.owner.for_repository(binding.id)
        env.session.repositories = {binding.id: binding}
        env.rid = binding.repository_id
        env.settings.github_base_branch = "main"
        env.key = memory_store_key("github", "owner", "repo")
    env.settings.sandbox_project_dir = "."
    root = tmp_path / env.session.target_binding.checkout_subdir
    root.mkdir(parents=True)

    def run(*args):
        return subprocess.check_output(
            [git, "-c", "user.name=Tester", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", *args], cwd=root, text=True,
        ).strip()

    def commit(text):
        (root / "app.py").write_text(text, encoding="utf-8")
        run("add", "-A")
        run("commit", "-qm", "change")
        sha = run("rev-parse", "HEAD")
        env.service.workspaces.resolve_repository_base.return_value = ("main", sha)
        return sha

    async def execute(script, **kwargs):
        if sys.platform == "win32":
            script = script.replace("python3 -I", shlex.quote(Path(sys.executable).as_posix()) + " -I")
        result = await asyncio.to_thread(
            subprocess.run, [shell, "-s"], cwd=tmp_path, input=script, text=True,
            capture_output=True, check=True,
        )
        return SimpleNamespace(exit_code=0, stdout=result.stdout)

    run("init", "-q", "-b", "main")
    env.runtime.sandbox.run.side_effect = execute
    env.root, env.git, env.commit = root, run, commit
    env.old = commit("login()")

    async def branch(**kwargs):
        return {"name": "main", "commit": {"sha": env.service.workspaces.resolve_repository_base.return_value[1]}}

    env.remote = SimpleNamespace(get_branch=branch)
    monkeypatch.setattr(repository_memory, "_platform_client", lambda *_: env.remote)
    env.refresh = lambda: env.service.refresh_changed(env.session, env.runtime, "qa")
    return env


async def initialize(repo):
    assert await repo.service.ensure_initialized(repo.session, repo.runtime, "qa") == "ready"
    repo.model.ainvoke.reset_mock()
    repo.model.ainvoke.return_value = reply(EMPTY)


async def merge(repo, number, sha, base="main"):
    async with repo.db.session() as db:
        row = await dao.upsert_pull_request(
            db, platform="gitee", owner="owner", repo="repo", number=number, state="merged",
            base_ref=base, source="external", merge_commit_sha=sha, head_sha="f" * 40,
        )
        return row.id


async def state(repo):
    async with repo.db.session() as db:
        return await dao.get_memory_state(db, repository_id=repo.rid)


async def text(repo, path="index.md"):
    item = await repo.service.store.aget(MEMORIES_NAMESPACE, repo.key.replace("index.md", path))
    return item.value["content"] if item else None


def test_refresh_log_bounds_identifiers_and_rejects_untrusted_commits(caplog):
    trace = repository_memory._RefreshLog("merge", base="private path", target="invalid\nmessage")
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    trace.emit("ready")
    message = caplog.records[-1].message
    assert "base_commit=- target_commit=-" in message
    assert "private" not in message and "invalid" not in message


@pytest.mark.parametrize("repo", ["github", "gitee"], indirect=True)
async def test_direct_push_without_any_pr_and_equal_tip_skips_fetch(repo, caplog):
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    await initialize(repo)
    platform = repo.session.target_binding.platform
    sha = repo.commit("private_function()")

    def handle(request):
        assert request.url.path.lower() == "/repos/owner/repo/branches/main"
        return httpx.Response(200, json={"name": "main", "commit": {"sha": sha}})

    client = GitHubClient if platform == "github" else GiteeClient
    repo.remote = client(
        "https://example.test", replace(repo.session.repo, token="mock-platform-only"),
        transport=httpx.MockTransport(handle),
    )
    published = []
    refresh = repo.service.refresh_changed
    assert await refresh(repo.session, repo.runtime, "qa", on_publish=published.append) == {repo.rid: "ready"}
    assert published == [repo.rid]
    assert (await state(repo)).commit_sha == sha
    async with repo.db.session() as db:
        assert await db.scalar(select(PullRequest)) is None and await db.scalar(select(WorkTask)) is None
    repo.service.workspaces.resolve_repository_base.reset_mock()
    repo.runtime.sandbox.run.reset_mock()
    assert await refresh(repo.session, repo.runtime, "qa", on_publish=published.append) == {repo.rid: "idle"}
    assert published == [repo.rid]
    repo.service.workspaces.resolve_repository_base.assert_not_awaited()
    repo.runtime.sandbox.run.assert_not_awaited()
    repo.model.ainvoke.assert_awaited_once()
    assert "trigger=branch mode=incremental status=ready" in caplog.text
    assert "private_function" not in caplog.text and "mock-platform-only" not in caplog.text


async def test_no_eager_initialization_or_refresh_due_to_pr_metadata(repo):
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.service.workspaces.resolve_repository_base.assert_not_awaited()
    await initialize(repo)
    await merge(repo, 3, repo.old, base="other")
    await merge(repo, 2, repo.old)
    assert await repo.refresh() == {repo.rid: "idle"}
    assert (await state(repo)).commit_sha == repo.old
    repo.model.ainvoke.assert_not_awaited()


async def test_same_turn_manual_checks_target_after_automatic_refresh(repo):
    await initialize(repo)
    first = repo.commit("login_v2()")
    turn = unbound(repo)
    assert await repo.service.refresh_changed(
        repo.session, repo.runtime, "qa", turn=turn, on_publish=turn.events.memory_changed,
    ) == {repo.rid: "ready"}
    same = await manual_refresh(repo, turn)
    assert same["reused"] and same["completed_mode"] == "incremental" and same["commit_sha"] == first
    assert len(publications(turn)) == 1
    repo.model.ainvoke.assert_awaited_once()
    second = repo.commit("login_v3()")
    new = await manual_refresh(repo, turn)
    assert not new["reused"] and new["updated"] and new["commit_sha"] == second
    assert repo.model.ainvoke.await_count == 2
    repo.model.ainvoke.return_value = reply(response())
    assert (await manual_refresh(repo, turn, force_rebuild=True))["mode"] == "forced"
    assert (await manual_refresh(repo, turn))["completed_mode"] == "forced"
    assert (await manual_refresh(repo, turn, force_rebuild=True))["reused"]
    assert repo.model.ainvoke.await_count == 3


async def test_automatic_failure_prevents_same_turn_force_but_preserves_old_read(repo):
    await initialize(repo)
    sha = repo.commit("login_v2()")
    turn = unbound(repo)
    repo.model.ainvoke.side_effect = RuntimeError("private provider failure")
    assert await repo.service.refresh_changed(repo.session, repo.runtime, "qa", turn=turn) == {repo.rid: "unavailable"}
    failure = await manual_refresh(repo, turn, force_rebuild=True)
    assert failure["details"]["stage"] == "revise" and failure["details"]["target_sha"] == sha
    assert failure["details"]["reused"] and "private" not in str(failure)
    old = await repo.service.conversation_index(turn, repo.db.binding_id, "qa")
    assert "Python" in old.content and old.status == "stale" and old.commit_sha == repo.old
    repo.model.ainvoke.assert_awaited_once()
    repo.model.ainvoke.side_effect = None
    assert (await manual_refresh(repo, unbound(repo)))["mode"] == "incremental"


async def test_manual_tool_revises_from_last_publication_and_auto_skips(repo):
    await initialize(repo)
    repo.service.workspaces.resolve_repository_base.reset_mock()
    sha = repo.commit("new_login()")
    repo.model.ainvoke.return_value = reply({
        "upsert": [{"kind": "feature", "slug": "login", "domain": "users",
                    "content": "新版登录", "source_paths": ["app.py"]}], "delete": [],
    })
    turn = unbound(repo)
    result = await manual_refresh(repo, turn)
    assert result["ok"] and result["updated"] and result["mode"] == "incremental"
    assert (result["previous_sha"], result["commit_sha"]) == (repo.old, sha)
    assert "features/login.md" in result["changes"]["modified"]
    assert "新版登录" in await text(repo, "features/login.md")
    assert [e["type"] for e in publications(turn)] == ["memory_changed"]
    repo.service.workspaces.resolve_repository_base.assert_awaited_once()
    prompt = json.loads(repo.model.ainvoke.await_args.args[0][1].content)
    assert (next(iter(prompt["context"]["changes"])), prompt["context"]["commit"]) == (repo.old, sha)
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.model.ainvoke.assert_awaited_once()


@pytest.mark.parametrize("case", ["history", "large_diff", "forced", "damaged"])
async def test_manual_rebuild_uses_one_fixed_snapshot(repo, case):
    await initialize(repo)
    if case == "history":
        repo.git("switch", "--orphan", "replacement")
    if case == "damaged":
        await repo.store.adelete(MEMORIES_NAMESPACE, repo.key)
        sha = repo.old
    else:
        sha = repo.commit("a" * 9000 if case == "large_diff" else "new_login()")

    async def generate(*args, **kwargs):
        row = await state(repo)
        assert row.status == "refreshing"
        assert 640 < (row.claim_expires_at - datetime.now(UTC)).total_seconds() <= 660
        return reply(response())

    repo.model.ainvoke.side_effect = generate
    result = await manual_refresh(repo, unbound(repo), force_rebuild=case == "forced")
    assert result["ok"] and result["updated"]
    assert result["mode"] == ("forced" if case == "forced" else "rebuild")
    repo.model.ainvoke.assert_awaited_once()
    prompt = json.loads(repo.model.ainvoke.await_args.args[0][1].content)
    assert prompt["context"]["commit"] == sha
    if case == "large_diff":
        assert not prompt["context"]["changes"][repo.old]["complete"]
    assert (await state(repo)).commit_sha == sha
    assert (await state(repo)).claim_expires_at is None


async def test_manual_invalid_patch_cannot_fall_back_to_full_generation(repo):
    await initialize(repo)
    original = await text(repo)
    repo.commit("new_login()")
    repo.model.ainvoke.return_value = reply({"invalid": "patch"})
    result = await manual_refresh(repo, unbound(repo))
    assert not result["ok"] and "增量更新" in result["message"]
    assert (await state(repo)).commit_sha == repo.old and await text(repo) == original
    repo.model.ainvoke.assert_awaited_once()


@pytest.mark.parametrize("damage", ["missing", "malformed", "modified", "missing_digest"])
async def test_same_tip_repairs_damaged_publication_before_reporting_current(repo, damage, monkeypatch):
    stamp = "2026-12-31 13:00"
    monkeypatch.setattr("ai_coding_harness.tools.memory.now_stamp", lambda: stamp)
    await initialize(repo)
    path = repo.key.replace("index.md", "features/login.md")
    original = await text(repo, "features/login.md")
    assert f"最后更新：{stamp}" in original
    expected = original.replace(f"最后更新：{stamp}", "最后更新：2026-12-31 13:01", 1)
    stamp = "2026-12-31 13:01"
    if damage == "missing":
        await repo.store.adelete(MEMORIES_NAMESPACE, path)
    elif damage == "missing_digest":
        namespace = ("repository_memory_publications",)
        receipt = (await repo.store.aget(namespace, repo.key)).value
        del receipt["digests"][path]
        await repo.store.aput(namespace, repo.key, receipt)
    else:
        await repo.store.aput(MEMORIES_NAMESPACE, path, {"content": [] if damage == "malformed" else "edited"})

    repo.model.ainvoke.return_value = reply(response())
    assert await repo.refresh() == {repo.rid: "ready"}
    assert await text(repo, "features/login.md") == expected
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.model.ainvoke.assert_awaited_once()


async def test_store_error_during_same_tip_check_does_not_trigger_rebuild(repo, monkeypatch):
    await initialize(repo)
    prior = await state(repo)

    async def unavailable(*args):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(repo.service, "store", SimpleNamespace(aget=repo.store.aget, abatch=unavailable))
    assert await repo.refresh() == {repo.rid: "unavailable"}
    current = await state(repo)
    assert (current.version, current.status, current.commit_sha) == (prior.version, "ready", repo.old)
    repo.model.ainvoke.assert_not_awaited()


async def test_late_numbers_batched_new_updated_deleted_and_reindexed(repo):
    await initialize(repo)
    first = repo.commit("logout()")
    second = repo.commit("logout()\nexit()")
    (repo.root / "app.py").write_text("uncommitted()", encoding="utf-8")
    ids = [await merge(repo, 2, second), await merge(repo, 103, first)]
    repo.model.ainvoke.return_value = reply({
        "upsert": [
            {"kind": "feature", "slug": "logout", "domain": "users", "content": "退出", "source_paths": ["app.py"]},
            {"kind": "directory", "content": "退出入口", "source_paths": ["app.py"]},
        ],
        "delete": [{"kind": "feature", "slug": "login", "evidence": ["app.py"]}],
    })
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == second
    prompt = json.loads(repo.model.ainvoke.await_args.args[0][1].content)
    assert (next(iter(prompt["context"]["changes"])), prompt["context"]["commit"]) == (repo.old, second)
    diff = next(json.loads(m["excerpt"])["text"] for m in prompt["materials"]
                if m["summary"] == f"diff {repo.old}" and m["path"] == "app.py")
    assert "-login()" in diff and "+exit()" in diff and "uncommitted" not in diff
    assert await text(repo, "features/login.md") is None
    detail = await repo.service.read_document(repo.session, repo.db.binding_id, "features/login.md")
    assert detail.missing and not detail.content
    for path in ("index.md", "domains/users.md"):
        body = await text(repo, path)
        assert "features/logout.md" in body and "features/login.md" not in body
    assert "退出入口" in await text(repo, "architecture/directory.md")
    async with repo.db.session() as db:
        for pid in ids:
            row = await db.get(PullRequest, pid)
            assert row.state == "merged" and row.synced_head_sha is None
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.model.ainvoke.assert_awaited_once()


@pytest.mark.parametrize("rewrite", [False, True])
async def test_missing_prior_object_or_rewritten_history_rebuilds_target(repo, rewrite):
    await initialize(repo)
    if rewrite:
        repo.git("switch", "--orphan", "rebased")
    sha = repo.commit("replacement()")
    if not rewrite:
        async with repo.db.session() as db:
            row = await dao.get_memory_state(db, repository_id=repo.rid, lock=True)
            row.commit_sha = "a" * 40
    repo.model.ainvoke.return_value = reply(response())
    assert await repo.refresh() == {repo.rid: "ready"}
    data = json.loads(repo.model.ainvoke.await_args.args[0][1].content)
    assert data["context"]["commit"] == sha
    assert any(m.get("excerpt") == "replacement()" for m in data["materials"])
    assert await repo.refresh() == {repo.rid: "idle"}


async def test_unsafe_patch_retries_without_losing_old_version(repo):
    await initialize(repo)
    prior = await text(repo)
    sha = repo.commit("next()")
    pid = await merge(repo, 12, sha)
    repo.model.ainvoke.return_value = reply({
        "upsert": [], "delete": [{"kind": "domain", "slug": "users", "evidence": ["app.py"]}],
    })
    assert await repo.refresh() == {repo.rid: "unavailable"}
    assert (await state(repo)).commit_sha == repo.old and await text(repo) == prior
    async with repo.db.session() as db:
        row = await db.get(PullRequest, pid)
        assert row.state == "merged"
    sha = repo.commit("third()")
    repo.model.ainvoke.return_value = reply(EMPTY)
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == sha


async def test_concurrent_refresh_reclaim_and_late_result_fenced(repo):
    await initialize(repo)
    sha = repo.commit("new()")
    await merge(repo, 8, sha)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await finish.wait()
        return reply(EMPTY)

    repo.model.ainvoke.side_effect = slow
    worker = asyncio.create_task(repo.refresh())
    await asyncio.wait_for(entered.wait(), timeout=10)
    try:
        assert await repo.refresh() == {repo.rid: "busy"}
        async with repo.db.session() as db:
            row = await dao.get_memory_state(db, repository_id=repo.rid, lock=True)
            row.claim_expires_at = datetime.now(UTC) - timedelta(days=2)
            await db.flush()
        repo.model.ainvoke.side_effect = None
        assert await repo.refresh() == {repo.rid: "ready"}
        newest = await text(repo)
    finally:
        finish.set()
    assert await worker == {repo.rid: "unavailable"}
    assert await text(repo) == newest
    assert (await state(repo)).commit_sha == sha


@pytest.mark.parametrize("manual", [False, True])
async def test_separate_store_receipt_recovers_without_second_generation(repo, monkeypatch, caplog, manual):
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    await initialize(repo)
    sha = repo.commit("new()")
    await merge(repo, 3, sha)
    publish = repository_memory.publish_documents

    async def interrupted(*args):
        await publish(*args)
        raise RuntimeError("business transaction interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(repository_memory, "publish_documents", interrupted)
        assert await repo.refresh() == {repo.rid: "unavailable"}
    assert (await state(repo)).commit_sha == repo.old
    assert "failure_stage=publish" in caplog.text
    assert "business transaction interrupted" not in caplog.text
    if manual:
        result = await manual_refresh(repo, unbound(repo))
        assert result["mode"] == "recovery" and result["updated"] and result["commit_sha"] == sha
    else:
        assert await repo.refresh() == {repo.rid: "ready"}
    assert "mode=recovery status=ready" in caplog.text
    assert (await state(repo)).commit_sha == sha
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.model.ainvoke.assert_awaited_once()


async def test_postgres_deletion_and_receipts_rollback_together(repo, monkeypatch):
    async with await psycopg.AsyncConnection.connect(postgres_dsn(), autocommit=True) as connection:
        store = AsyncPostgresStore(connection)
        await store.setup()
        repo.service.store = store
        repo.service.settings_for = lambda _: repo.settings.model_copy(update={"database_url": None})
        await initialize(repo)
        prior = await text(repo)
        sha = repo.commit("no_login()")
        await merge(repo, 8, sha)
        repo.model.ainvoke.return_value = reply({
            "upsert": [], "delete": [{"kind": "feature", "slug": "login", "evidence": ["app.py"]}],
        })
        publish = repository_memory.publish_documents

        async def interrupted(*args):
            await publish(*args)
            raise RuntimeError("interrupted before commit")

        with monkeypatch.context() as patch:
            patch.setattr(repository_memory, "publish_documents", interrupted)
            assert await repo.refresh() == {repo.rid: "unavailable"}
        assert await text(repo) == prior and await text(repo, "features/login.md")
        assert (await state(repo)).commit_sha == repo.old
        assert await repo.refresh() == {repo.rid: "ready"}
        assert await text(repo, "features/login.md") is None


async def test_refresh_timeout_releases_claim_without_acknowledging(repo, caplog):
    await initialize(repo)
    pid = await merge(repo, 7, repo.commit("changed()"))
    wait = asyncio.Event()
    entered = asyncio.Event()

    async def stalled(*args):
        entered.set()
        await wait.wait()

    repo.service.workspaces.resolve_repository_base.side_effect = stalled
    repo.settings.memory_auto_timeout_seconds = 1
    assert await repo.refresh() == {repo.rid: "unavailable"}
    assert entered.is_set()
    assert "status=timeout" in caplog.text and "failure_stage=fetch" in caplog.text
    current = await state(repo)
    assert (current.status, current.commit_sha) == ("failed", repo.old)
    async with repo.db.session() as db:
        assert (await db.get(PullRequest, pid)).state == "merged"
    repo.model.ainvoke.assert_not_awaited()


async def test_remote_tracking_branch_behind_known_merge_retries(repo):
    await initialize(repo)
    sha = repo.commit("new()")
    await merge(repo, 7, sha)
    repo.service.workspaces.resolve_repository_base.return_value = ("main", repo.old)
    assert await repo.refresh() == {repo.rid: "idle"}

    async def latest(**kwargs):
        return {"name": "main", "commit": {"sha": sha}}

    repo.remote.get_branch = latest
    assert await repo.refresh() == {repo.rid: "unavailable"}
    repo.model.ainvoke.assert_not_awaited()
    assert (await state(repo)).commit_sha == repo.old
    repo.service.workspaces.resolve_repository_base.return_value = ("main", sha)
    assert await repo.refresh() == {repo.rid: "ready"}


@pytest.mark.parametrize("strategy", ["merge", "squash", "rebase"])
async def test_refresh_compares_result_commits_across_git_strategies(repo, strategy):
    await initialize(repo)
    repo.git("switch", "-qc", "topic")
    source = repo.commit("topic()")
    repo.git("switch", "-q", "main")
    (repo.root / "other.py").write_text("main()", encoding="utf-8")
    repo.git("add", "other.py")
    repo.git("commit", "-qm", "main change")
    if strategy == "merge":
        repo.git("merge", "--no-ff", "-qm", "merge", "topic")
    elif strategy == "squash":
        repo.git("merge", "--squash", "topic")
        repo.git("commit", "-qm", "squash")
    else:
        repo.git("rebase", "main", "topic")
        repo.git("switch", "-q", "main")
        repo.git("merge", "--ff-only", "topic")
    result = repo.git("rev-parse", "HEAD")
    assert result != source
    repo.service.workspaces.resolve_repository_base.return_value = ("main", result)
    await merge(repo, 7, result)
    assert await repo.refresh() == {repo.rid: "ready"}
    data = json.loads(repo.model.ainvoke.await_args.args[0][1].content)
    assert data["context"]["commit"] == result
    assert set(data["context"]["changes"][repo.old]["paths"]) == {"other.py", "app.py"}


async def test_remote_advance_during_generation_is_seen_on_next_turn(repo):
    await initialize(repo)
    pinned = repo.commit("changed()")

    async def advance(*args, **kwargs):
        repo.commit("later()")
        return reply(EMPTY)

    repo.model.ainvoke.side_effect = advance
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == pinned
    repo.model.ainvoke.side_effect = None
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == repo.git("rev-parse", "HEAD")


async def test_rollback_rebuilds_and_wrong_fetch_never_publishes(repo):
    await initialize(repo)
    repo.commit("other()")
    assert await repo.refresh() == {repo.rid: "ready"}
    latest = (await state(repo)).commit_sha

    async def branch(**kwargs):
        return {"name": "main", "commit": {"sha": repo.old}}

    repo.remote.get_branch = branch
    assert await repo.refresh() == {repo.rid: "unavailable"}
    assert (await state(repo)).commit_sha == latest
    repo.service.workspaces.resolve_repository_base.return_value = ("main", repo.old)
    repo.model.ainvoke.return_value = reply(response())
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == repo.old


@pytest.mark.parametrize("raw", [None, {}, {"name": "main"}, {"name": "main", "commit": {"sha": "0"*40}},
                                 {"name": "wrong", "commit": {"sha": "a"*40}}])
async def test_invalid_tip_cannot_be_a_cache_hit(repo, raw):
    await initialize(repo)

    async def bad(**kwargs):
        return raw

    repo.remote.get_branch = bad
    assert await repo.refresh() == {repo.rid: "unavailable"}
    assert (await state(repo)).commit_sha == repo.old
    repo.model.ainvoke.assert_not_awaited()


async def test_default_branch_cache_uses_no_checkout_and_old_receipts_are_readable(repo):
    await initialize(repo)
    repo.settings.gitee_base_branch = ""

    async def default(**kwargs):
        return {"default_branch": "main"}

    repo.remote.get_repo = default
    namespace = ("repository_memory_publications",)
    previous = await repo.store.aget(namespace, repo.key)
    for doc in previous.value["draft"]["documents"]:
        assert doc.pop("verified_commit") == repo.old
    await repo.store.aput(namespace, repo.key, {**previous.value, "covered": {"3": "legacy"}})
    repo.service.workspaces.resolve_repository_base.reset_mock()
    assert await repo.refresh() == {repo.rid: "idle"}
    assert await repo.service.ensure_initialized(repo.session, repo.runtime, "qa") == "ready"
    repo.service.workspaces.resolve_repository_base.assert_not_awaited()
    target = repo.commit("new()")
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == target
    current = (await repo.store.aget(namespace, repo.key)).value
    assert "covered" not in current
    assert {doc["verified_commit"] for doc in current["draft"]["documents"]} == {target}
