"""Regressions for model-selected plan delivery and explicit PR continuation."""

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import Plan, PlanCheckout, PlanStep, WorkTask
from ai_coding_harness.server.intent import SOURCE_LLM, IntentDecision
from ai_coding_harness.server.turn.chat import ChatTurn
from ai_coding_harness.server.turn.intent import TurnContext, TurnIntent
from ai_coding_harness.server.turn.records import TurnRecords
from ai_coding_harness.session.manager import Session, SessionManager, SessionRuntime
from tests.sqlite_database import SQLiteTestDatabase


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", [True, False], ids=["natural-language-plan-81", "new-session-pr-39"])
async def test_target_is_bound_before_executor_ignoring_old_task_9(tmp_path, monkeypatch, delivery):
    settings = Settings(
        _env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'target.sqlite3'}",
    )
    database = SQLiteTestDatabase(settings)
    await database.prepare()
    sha = "a" * 40
    try:
        async with database.session() as db:
            old = await dao.create_session(db, public_id=uuid4(), user_id=1)
            child = await dao.create_session(db, public_id=uuid4(), user_id=1)
            for row in (old, child):
                await dao.create_repository(
                    db, session_id=row.id, owner="team", name="backend",
                    url="https://gitee.com/team/backend",
                )
            db.add(WorkTask(
                id=9, user_id=1, session_id=old.id, git_platform="gitee", owner="team",
                repo="backend", requirement_summary="old unrelated task", status="active",
            ))
            source = old if delivery else child
            if delivery:
                await add_binding(
                    db, session_id=source.id, platform="gitee", owner="team", name="frontend",
                    url="https://gitee.com/team/frontend", alias="web",
                )
                binding = (await list_bindings(db, source.id))[1]
                db.add(Plan(id=81, session_id=source.id, owner="team", repo="frontend",
                            content="frontend", format_version=2, status="failed"))
                await db.flush()
                db.add(PlanStep(
                    plan_id=81, step_id="UI", position=1, goal="UI", status="done",
                    depends_on=[], write_scope=[], done_criteria=[], session_repo_id=binding.id,
                ))
                db.add(PlanCheckout(
                    plan_id=81, session_repo_id=binding.id, base_ref="master", base_commit=sha,
                ))
                scope = dao.WorkTaskScope(1, "gitee", "team", "frontend", plan_id=81, session_id=source.id)
                task = await dao.create_work_task(
                    db, scope=scope, title="frontend", requirement_summary="existing",
                    base_ref="master", branch=f"harness/plan-81-repo-{binding.id}",
                )
                expected_task_id = task.id
            else:
                binding, = await list_bindings(db, source.id)
                expected_task_id = None

        session = Session(
            public_id=str(source.public_id), db_id=source.id, user_id=1,
            repo=RepoSpec(owner="team", repo="backend"),
            repo_url="https://gitee.com/team/backend",
        )
        sandbox = SimpleNamespace(run=AsyncMock(side_effect=(
            [SimpleNamespace(exit_code=0, stdout=f"master\n{sha}"), SimpleNamespace(exit_code=0)]
            if delivery else [SimpleNamespace(exit_code=0, stdout=f"__HARNESS_SYNCED__ {sha}", stderr="")]
        )))
        manager = object.__new__(SessionManager)
        manager._db, manager._settings = database, settings
        manager._safety = manager._store = None
        manager.ensure_runtime = AsyncMock(return_value=SessionRuntime(sandbox=sandbox, backend=object()))
        client = SimpleNamespace(get_pull=AsyncMock(return_value={
            "number": 39, "state": "open", "title": "resume",
            "head": {"ref": "feature/approval", "sha": sha}, "base": {"ref": "master"},
        }))
        monkeypatch.setattr("ai_coding_harness.tools.git.build_git_client", lambda *_: client)
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(
            text='{"action":"deliver_plan","plan_id":81}' if delivery
            else '{"action":"resume_pr","pr_number":39}',
        )))
        intents = SimpleNamespace(
            _db=database, _classifier_for=lambda _: model,
            load_context=AsyncMock(return_value=TurnContext()),
            detect=AsyncMock(return_value=IntentDecision("coding", SOURCE_LLM, "coding")),
            rejudge=AsyncMock(),
        )
        intents.choose_task_target = partial(TurnIntent.choose_task_target, intents)

        async def execute(scoped_session, runtime, _message, _intent, _terms, *, state, **kwargs):
            assert state.work_task_id != 9
            assert (state.work_task_payload["branch"], state.work_task_payload["base_ref"]) == (
                runtime.branch, runtime.base_ref,
            )
            if delivery:
                assert state.delivery_only
                assert scoped_session.repo.repo == "frontend"
                assert runtime.repo_dir.endswith(f"/plans/plan-81/repo-{binding.id}")
                assert state.work_task_id == expected_task_id
            else:
                assert scoped_session.repo.repo == "backend"
                assert runtime.repo_dir.endswith(f"/pulls/repo-{binding.id}/pr-39")
                assert state.execution_pr_number == 39
                assert state.work_task_payload["session_id"] == child.id
            yield {"type": "ai", "content": "bound"}

        turn = ChatTurn(
            settings=settings, database=database, manager=manager, intents=intents,
            clarifications=SimpleNamespace(clear=AsyncMock()), records=TurnRecords(database=database),
            executor=SimpleNamespace(execute=execute),
        )
        message = ("把第 81 号方案已经做好的前端提交推送，然后建个 PR"
                   if delivery else "继续处理 39 号 PR 上的合并冲突")
        frames = [frame async for frame in turn.chat(session, message)]
        assert frames == [{"type": "ai", "content": "bound"}, {"type": "done"}]
        assert message in model.ainvoke.await_args.args[0][1]["content"]
        async with database.session() as db:
            assert (await db.get(WorkTask, 9)).status == "active"
            if delivery:
                assert (await db.get(Plan, 81)).status == "failed"
    finally:
        await database.dispose()
