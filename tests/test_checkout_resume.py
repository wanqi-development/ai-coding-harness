"""Two-phase checkout preparation on isolated PostgreSQL schemas."""

import asyncio
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.dao.work_tasks import close_locked_task
from ai_coding_harness.db.models import (
    Plan,
    PlanCheckout,
    PlanRepository,
    WorkTask,
    WorkTaskRepository,
)
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import WorkspaceManager
from tests.git_repo import GIT, git, requires_git
from tests.test_work_tasks import _database

A, B = "a" * 40, "b" * 40


def manager(database):
    return WorkspaceManager(settings=Settings(_env_file=None), database=database, store=None, safety=None)


def success(stdout=""):
    return SimpleNamespace(exit_code=0, stdout=stdout)


async def create(database, *, plan=False, multi=False):
    session = database.owner
    async with database.session() as db:
        if multi:
            await add_binding(db, session_id=session.db_id, platform="gitee", owner="owner",
                              name="other", url="https://gitee.com/owner/other")
            session.set_repositories(await list_bindings(db, session.db_id))
        if plan:
            db.add(Plan(id=7, session_id=session.db_id, format_version=2, status="executing", content="test"))
            await db.flush()
            db.add(PlanRepository(plan_id=7, session_repo_id=database.binding_id, position=1))
            await db.flush()
        task = await dao.create_work_task(
            db, session=session, session_repo_id=database.binding_id, plan_id=7 if plan else None,
            repository_ids=list(session.repositories), title="test", requirement_summary="test",
        )
        return (await dao.get_task_by_id(db, session=session, task_id=task.id)).repositories


async def read(database, row):
    async with database.session() as db:
        return await dao.get_task_repository(db, session=database.owner, task_id=row.task_id,
                                             session_repo_id=row.session_repo_id)


@pytest.mark.parametrize("plan", [False, True])
async def test_resume_uses_committed_base_and_finishes_once(tmp_path, plan):
    async with _database(tmp_path) as (database, _):
        row, = await create(database, plan=plan)
        session = database.owner
        calls = []

        async def run(command, **kwargs):
            calls.append(command)
            if "git -c credential.helper= clone" in command or "fetch --no-write-fetch-head" in command:
                return success(f"main\n{A if len(calls) == 1 else B}")
            # A second connection must see the baseline and acquire a row lock during Git work.
            async with database.session() as db:
                current = await db.scalar(select(WorkTaskRepository).with_for_update(nowait=True))
                assert current.base_commit == A and current.base_ref == "main"
                assert current.branch and not current.prepared
                assert not await db.get(PlanCheckout, (7, row.session_repo_id))
            raise TimeoutError("lost checkout result")

        workspaces = manager(database)
        runtime = SandboxRuntime(sandbox=SimpleNamespace(run=run), backend=object())
        with pytest.raises(TimeoutError):
            await workspaces.prepare_checkout(session, runtime, row)
        assert len(calls) == 2
        runtime.sandbox.run = AsyncMock(return_value=success())
        pending = await read(database, row)
        with pytest.raises(ValueError, match="尚未准备"):
            await workspaces.prepare_checkout(session, runtime, pending, existing=True)
        runtime.sandbox.run.assert_not_awaited()
        runtime.sandbox.run.return_value = SimpleNamespace(exit_code=1)
        with pytest.raises(ValueError, match="已登记基线"):
            await workspaces.prepare_checkout(session, runtime, pending)
        runtime.sandbox.run.assert_awaited_once()
        failed = runtime.sandbox.run.await_args.args[0]
        assert A in failed and "fetch" not in failed
        unchanged = await read(database, row)
        assert unchanged.base_commit == A and not unchanged.prepared

        runtime.sandbox.run = AsyncMock(return_value=success())
        for _ in range(2):
            # A worker may have loaded its row before the first worker even started.
            await manager(database).prepare_checkout(session, runtime, row)
        assert runtime.sandbox.run.await_count == 2
        first, second = (call.args[0] for call in runtime.sandbox.run.await_args_list)
        assert A in first and "fetch" not in first and "worktree add" in first
        assert A in second and "worktree add" not in second
        assert (await read(database, row)).prepared
        async with database.session() as db:
            saved = await db.get(PlanCheckout, (7, row.session_repo_id))
            assert (saved.base_commit if saved else None) == (A if plan else None)


@pytest.mark.parametrize("during", ["fetch", "checkout", "changed_ref"])
async def test_task_changes_prevent_checkout_completion(tmp_path, during):
    async with _database(tmp_path) as (database, _):
        row, = await create(database, plan=True)

        async def run(command, **kwargs):
            fetch = "fetch --no-write-fetch-head" in command
            if fetch == (during == "fetch"):
                async with database.session() as db:
                    if during == "changed_ref":
                        current = await db.scalar(select(WorkTaskRepository).with_for_update(nowait=True))
                        current.base_ref = ""
                    else:
                        await close_locked_task(db, await db.get(WorkTask, row.task_id, with_for_update=True))
            return success(f"main\n{A}")

        runtime = SandboxRuntime(sandbox=SimpleNamespace(run=run), backend=object())
        with pytest.raises(ValueError):
            await manager(database).prepare_checkout(database.owner, runtime, row)
        current = await read(database, row)
        assert not current.prepared
        assert current.base_commit == ("" if during == "fetch" else A)
        async with database.session() as db:
            assert not await db.get(PlanCheckout, (7, row.session_repo_id))


async def test_duplicate_workers_and_independent_repositories(tmp_path):
    async with _database(tmp_path) as (database, _):
        left, right = await create(database, multi=True)
        barrier = asyncio.Barrier(2)
        fetches = []
        creates = []

        async def run(command, **kwargs):
            if "fetch --no-write-fetch-head" in command:
                fetches.append(command)
                await asyncio.wait_for(barrier.wait(), 5)
                return success(f"main\n{A}")
            if "worktree add" in command:
                creates.append(command)
            return success()

        runtime = SandboxRuntime(sandbox=SimpleNamespace(run=run), backend=object())
        await asyncio.wait_for(asyncio.gather(*(
            manager(database).prepare_checkout(database.owner, runtime, row) for row in (left, left, right)
        )), timeout=15)
        assert len(fetches) == len(creates) == 2
        assert (await read(database, left)).prepared and (await read(database, right)).prepared


@requires_git
async def test_real_git_retry_after_both_commit_failures(tmp_path):
    git_shell = Path(GIT).resolve().parent.parent / "bin" / "sh.exe"
    shell = str(git_shell) if git_shell.is_file() else shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell unavailable")
    remote = tmp_path / "origin"
    remote.mkdir()
    git(remote, "init", "-q", "-b", "main")
    git(remote, "commit", "--allow-empty", "-qm", "A")
    base = git(remote, "rev-parse", "HEAD").strip()
    async with _database(tmp_path) as (database, _):
        row, = await create(database, plan=True)
        session = database.owner
        binding = session.get_repository(row.session_repo_id)
        checkout = tmp_path / "tasks" / str(row.task_id) / str(binding.repository_id)
        calls = []

        async def run(command, **kwargs):
            calls.append(command)
            script = command.replace(session.repo.web_url, remote.as_uri())
            assert "https://" not in script
            proc = await asyncio.to_thread(
                subprocess.run, [shell, "-s"], input=script, cwd=tmp_path, check=False,
                capture_output=True, text=True, timeout=30,
            )
            assert proc.returncode == 0, proc.stderr
            return success(proc.stdout)

        runtime = SandboxRuntime(sandbox=SimpleNamespace(run=run), backend=object())

        def interrupt(*args):
            raise RuntimeError("interrupt transaction")

        async def attempt():
            workspaces = manager(database)
            workspaces._root = PurePosixPath(tmp_path.as_posix() if not tmp_path.drive else (
                "/" + tmp_path.drive[0].lower() + tmp_path.as_posix()[2:]
            ))
            return await workspaces.prepare_checkout(session, runtime, row)

        for model, operation in [(WorkTaskRepository, "before_update"), (PlanCheckout, "before_insert")]:
            event.listen(model, operation, interrupt)
            try:
                with pytest.raises(RuntimeError, match="interrupt transaction"):
                    await attempt()
            finally:
                event.remove(model, operation, interrupt)
            current = await read(database, row)
            assert not current.prepared
            assert current.base_commit == ("" if model is WorkTaskRepository else base)
            assert checkout.exists() == (model is PlanCheckout)
            async with database.session() as db:
                assert not await db.get(PlanCheckout, (7, binding.id))

        draft = checkout / "draft.txt"
        draft.write_text("staged")
        git(checkout, "add", "draft.txt")
        draft.write_text("working")
        (checkout / "local.txt").write_text("untracked")
        git(remote, "commit", "--allow-empty", "-qm", "B")
        assert git(remote, "rev-parse", "HEAD").strip() != base
        await attempt()
        assert "fetch" not in calls[-1]
        assert git(checkout, "rev-parse", "HEAD").strip() == base
        assert git(checkout, "show", ":draft.txt") == "staged"
        assert draft.read_text() == "working"
        assert (checkout / "local.txt").read_text() == "untracked"
        assert (await read(database, row)).prepared
        async with database.session() as db:
            assert (await db.get(PlanCheckout, (7, binding.id))).base_commit == base
