"""Incremental memory using real Git objects, PostgreSQL claims and a deterministic model."""

import asyncio
import json
import logging
import shutil
import subprocess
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
from tests.postgres_database import postgres_dsn
from tests.test_memory_initialization import (
    env,  # noqa: F401 - shared PostgreSQL fixture
    reply,
    response,
)
from tests.test_turn_pull_sync import github, pull, service

EMPTY = {"upsert": [], "delete": []}


@pytest.fixture
async def repo(env, tmp_path, request):  # noqa: F811 - pytest fixture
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
        result = await asyncio.to_thread(
            subprocess.run, [shell, "-s"], cwd=tmp_path, input=script, text=True,
            capture_output=True, check=True,
        )
        return SimpleNamespace(exit_code=0, stdout=result.stdout)

    run("init", "-q", "-b", "main")
    env.runtime.sandbox.run.side_effect = execute
    env.root, env.git, env.commit = root, run, commit
    env.old = commit("login()")
    env.refresh = lambda: env.service.refresh_pending(env.session, env.runtime, "qa")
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
    trace.pulls = {i: 100 + i for i in range(25)}
    trace.processed = tuple(trace.pulls)
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    trace.emit("ready")
    message = caplog.records[-1].message
    assert "base_commit=- target_commit=-" in message
    assert "pending_count=25" in message and "processed_count=25" in message
    assert message.count("119]") == 2 and "120" not in message.split(" duration_ms=")[0]


@pytest.mark.parametrize("repo", ["github", "gitee"], indirect=True)
async def test_external_pull_scan_to_publication_and_replay(repo, caplog):
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    await initialize(repo)
    assert "trigger=initial mode=full status=ready" in caplog.text
    platform = repo.session.target_binding.platform
    sha = repo.commit("private_function()")
    raw = dict(pull(42), title="private title", merge_commit_sha=sha)
    if platform == "github":
        raw["state"] = "closed"  # merged_at carries the merge result on GitHub.

    def handle(request):
        assert request.url.path.lower() == "/repos/owner/repo/pulls"
        assert request.url.params["state"] == "all"
        return httpx.Response(200, json=[raw])

    client = GitHubClient if platform == "github" else GiteeClient
    remote = client(
        "https://example.test", replace(repo.session.repo, token="mock-platform-only"),
        transport=httpx.MockTransport(handle),
    )
    sync = service(repo.db, remote)
    assert await sync.run(repo.session)
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == sha
    async with repo.db.session() as db:
        row = (await db.scalars(select(PullRequest))).one()
        assert (row.number, row.source, row.state, row.memory_status) == (42, "external", "merged", "completed")
        assert row.memory_synced_at and await db.scalar(select(WorkTask)) is None
    assert await sync.run(repo.session)
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.model.ainvoke.assert_awaited_once()
    logs = [r.message for r in caplog.records if r.name == repository_memory.__name__]
    assert len(logs) == 2
    assert f"repository_id={repo.rid} trigger=merge mode=incremental status=ready" in logs[-1]
    assert f"base_commit={repo.old} target_commit={sha}" in logs[-1]
    assert "processed_count=1 processed_prs=[42] duration_ms=" in logs[-1]
    assert "private" not in logs[-1] and "mock-platform-only" not in logs[-1]


async def test_no_eager_initialization_direct_push_or_unrelated_branch(repo):
    assert await repo.refresh() == {repo.rid: "idle"}
    await initialize(repo)
    repo.commit("direct()")
    await merge(repo, 3, repo.old, base="other")
    assert await repo.refresh() == {repo.rid: "idle"}
    await merge(repo, 2, repo.old)
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == repo.old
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
    assert (prompt["from"], prompt["to"]) == (repo.old, second)
    diff = prompt["changes"]["app.py"]["text"]
    assert "-login()" in diff and "+exit()" in diff and "uncommitted" not in diff
    assert await text(repo, "features/login.md") is None
    for path in ("index.md", "domains/users.md"):
        body = await text(repo, path)
        assert "features/logout.md" in body and "features/login.md" not in body
    assert "退出入口" in await text(repo, "architecture/directory.md")
    async with repo.db.session() as db:
        for pid in ids:
            row = await db.get(PullRequest, pid)
            assert row.memory_status == "completed" and row.memory_synced_at
    assert await repo.refresh() == {repo.rid: "idle"}
    repo.model.ainvoke.assert_awaited_once()


@pytest.mark.parametrize("rewrite", [False, True])
async def test_missing_merge_sha_or_changed_history_rebuilds_target(repo, rewrite):
    await initialize(repo)
    if rewrite:
        repo.git("switch", "--orphan", "rebased")
    sha = repo.commit("replacement()")
    await merge(repo, 13, sha if rewrite else None)
    repo.model.ainvoke.return_value = reply(response())
    assert await repo.refresh() == {repo.rid: "ready"}
    data = json.loads(repo.model.ainvoke.await_args.args[0][1].content)
    assert data["commit"] == sha and data["excerpts"]["app.py"] == "replacement()"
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
        assert (row.state, row.memory_status) == ("merged", "pending")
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
            row.updated_at = datetime.now(UTC) - timedelta(days=2)
            await db.flush()
            await dao.advance_memory_scan(
                db, repository_id=repo.rid, version=row.version, base_ref="main", until=datetime.now(UTC),
            )
        repo.model.ainvoke.side_effect = None
        assert await repo.refresh() == {repo.rid: "ready"}
        newest = await text(repo)
    finally:
        finish.set()
    assert await worker == {repo.rid: "unavailable"}
    assert await text(repo) == newest
    assert (await state(repo)).commit_sha == sha


async def test_separate_store_receipt_recovers_without_second_generation(repo, monkeypatch, caplog):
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
    assert "pending_prs=[3] processed_count=0" in caplog.text
    assert "business transaction interrupted" not in caplog.text
    assert await repo.refresh() == {repo.rid: "ready"}
    assert "mode=recovery status=ready" in caplog.text and "processed_prs=[3]" in caplog.text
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
    repo.settings.model_primary_timeout_seconds = 1
    assert await repo.refresh() == {repo.rid: "unavailable"}
    assert entered.is_set()
    assert "status=timeout" in caplog.text and "failure_stage=resolve_base" in caplog.text
    current = await state(repo)
    assert (current.status, current.commit_sha) == ("failed", repo.old)
    async with repo.db.session() as db:
        assert (await db.get(PullRequest, pid)).memory_status == "pending"
    repo.model.ainvoke.assert_not_awaited()


async def test_remote_tracking_branch_behind_known_merge_retries(repo):
    await initialize(repo)
    sha = repo.commit("new()")
    await merge(repo, 7, sha)
    repo.service.workspaces.resolve_repository_base.return_value = ("main", repo.old)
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
    assert data["to"] == result
    assert set(data["changes"]) == {"other.py", "app.py"}


async def test_changed_merge_evidence_is_not_acknowledged(repo):
    await initialize(repo)
    pid = await merge(repo, 7, repo.commit("changed()"))

    async def correct_merge(*args, **kwargs):
        async with repo.db.session() as db:
            row = await db.get(PullRequest, pid)
            row.merge_commit_sha = repo.old
        return reply(EMPTY)

    repo.model.ainvoke.side_effect = correct_merge
    assert await repo.refresh() == {repo.rid: "unavailable"}
    assert (await state(repo)).commit_sha == repo.old
    async with repo.db.session() as db:
        assert (await db.get(PullRequest, pid)).memory_status == "pending"
