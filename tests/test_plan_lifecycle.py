"""Exercise plan authorization through the actual task and plan tools."""

import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import Plan, PlanStep
from ai_coding_harness.session.task_context import TaskContext
from tests.test_structured_plans import _tools
from tests.test_work_tasks import _context, _database, _invoke
from tests.turn_context import tool_config, turn_context


async def _publish(db, turn):
    tools = _tools(db, db.owner.db_id, user_id=db.owner.user_id)
    config = tool_config(turn)
    result = await tools["create_plan"].ainvoke({
        "title": "测试方案", "content": "测试范围",
        "steps": [{"step_id": "S1", "session_repo_id": db.binding_id, "goal": "实现",
                   "content_md": "实现步骤", "done_criteria": ["验证"]}],
    }, config=config)
    pid = json.loads(result)["plan_id"]
    assert "已发布" in await _status(tools, turn, pid, "publish")
    return tools, pid


async def _status(tools, turn, pid, action):
    return await tools["updatePlanStatus"].ainvoke(
        {"plan_id": pid, "action": action}, config=tool_config(turn),
    )


async def _open(db, turn, pid):
    return await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})


async def _record(db, turn, pid, step="S1", key=None, status="running", **kwargs):
    task = TaskContext(db.owner.db_id, key or db.binding_id, "/tree", task_id=turn.task_id,
                       plan_id=pid, operation="execute")
    turn.runtime = turn_context(task=task).runtime
    tools = _tools(db, db.owner.db_id, reader="coder", user_id=db.owner.user_id)
    return json.loads(await tools["recordPlanStep"].ainvoke({
        "plan_id": pid, "step_id": step, "status": status, **kwargs,
    }, config=tool_config(turn)))


async def test_open_claim_finish_and_replay_without_pr(tmp_path):
    async with _database(tmp_path) as (db, _):
        tools, pid = await _publish(db, _context(db))
        turn = _context(db)
        turn.events = Mock()
        await tools["getPlanReference"].ainvoke({"plan_id": pid}, config=tool_config(turn))
        assert not turn.plan.confirmed_plan_id
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == "awaiting_confirmation"
        opened = await _open(db, turn, pid)
        assert opened["plan_status"] == "pending" and turn.plan.confirmed_plan_id == pid
        assert not opened["repositories"][0]["prepared"] and turn.workspace is None
        assert await _open(db, turn, pid) == opened
        turn.events.plan_changed.assert_called_once_with(pid)
        other = _context(db)
        await _invoke(db, other, "openWorkTask", target={"task_id": turn.task_id})
        assert (await _record(db, other, pid))["code"] == "STEP_CLAIM_BLOCKED"
        turn.plan = PlanState.restore(turn.plan.checkpoint())
        running = await _record(db, turn, pid)
        assert running["plan_status"] == turn.opened_task["plan_status"] == "executing"
        assert (await _record(db, turn, pid))["code"] == "STEP_CLAIM_BLOCKED"
        token = running["execution_token"]
        assert (await _record(db, turn, pid, status="resume"))["execution_token"] == token
        result = {"status": "done", "checks": [{"criterion": 1, "observation": "ok"}]}
        assert (await _record(db, turn, pid, execution_token="old", **result))["code"] == "STEP_CLAIM_BLOCKED"
        done = await _record(db, turn, pid, execution_token=token, **result)
        assert done["plan_status"] == turn.opened_task["plan_status"] == "done"
        assert (await _record(db, turn, pid, execution_token=token, **result))["idempotent"]
        async with db.session() as sql:
            plan = await sql.get(Plan, pid)
            assert plan.started_at <= plan.finished_at and plan.status == "done"
            assert (await dao.get_task_by_plan(sql, session=db.owner, plan_id=pid)).status == "active"


async def test_publication_and_revision_require_new_authorization(tmp_path):
    async with _database(tmp_path) as (db, _):
        publisher = _context(db)
        tools, pid = await _publish(db, publisher)
        publisher.plan = PlanState.restore(publisher.plan.checkpoint())
        assert (await _open(db, publisher, pid))["code"] == "PLAN_CONFIRMATION_REQUIRED"
        async with db.session() as sql:
            assert await dao.get_task_by_plan(sql, session=db.owner, plan_id=pid) is None
        old, editor = _context(db), _context(db)
        await tools["create_plan"].ainvoke({"plan_id": pid, "title": "修订"}, config=tool_config(editor))
        assert (await _open(db, old, pid))["code"] == "PLAN_CHANGED"
        editor.restore_qa_view()
        assert (await _open(db, editor, pid))["code"] == "PLAN_CONFIRMATION_REQUIRED"
        turn = _context(db)
        await _open(db, turn, pid)
        async with db.session() as sql:
            (await sql.get(Plan, pid)).updated_at = datetime.now(UTC)
        assert (await _record(db, turn, pid))["code"] == "PLAN_CHANGED"
        revised = json.loads(await tools["create_plan"].ainvoke(
            {"plan_id": pid, "title": "再次修订"}, config=tool_config(turn),
        ))
        assert revised["status"] == turn.opened_task["plan_status"] == "awaiting_confirmation"
        assert (await _open(db, turn, pid))["code"] == "PLAN_CONFIRMATION_REQUIRED"


async def test_no_direct_actions_or_cross_task_confirmation(tmp_path):
    async with _database(tmp_path) as (db, _):
        tools, pid = await _publish(db, _context(db))
        turn = _context(db)
        await _invoke(db, turn, "openWorkTask", target={
            "document": {"session_repo_ids": [db.binding_id], "requirement": "文档"},
        })
        for action in ("confirm", "start", "retry", "complete", "fail"):
            assert json.loads(await _status(tools, turn, pid, action))["code"] == "INVALID_ARGUMENTS"
        assert (await _open(db, turn, pid))["code"] == "TARGET_MISMATCH"
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == "awaiting_confirmation"


@pytest.mark.parametrize("terminal", ["done", "closed", "superseded"])
async def test_terminal_plan_stays_terminal(tmp_path, terminal):
    async with _database(tmp_path) as (db, _):
        _, pid = await _publish(db, _context(db))
        async with db.session() as sql:
            await dao.set_plan_status(sql, pid, terminal, session_id=db.owner.db_id)
        assert not (await _open(db, _context(db), pid))["ok"]
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == terminal


async def test_retry_preserves_failure_budget_and_replan_requirement(tmp_path):
    async with _database(tmp_path) as (db, _):
        _, pid = await _publish(db, _context(db))
        turn = _context(db)
        await _open(db, turn, pid)
        async with db.session() as sql:
            await dao.set_plan_status(sql, pid, "failed", session_id=db.owner.db_id)
            step = await sql.get(PlanStep, (pid, "S1"))
            step.status = "failed"
            step.evidence = {"failure_run": turn.retry_scope, "failures": 3, "failure_reason": "broken"}
        resumed = _context(db)
        resumed.retry_scope = turn.retry_scope
        await _open(db, resumed, pid)
        resumed.plan = PlanState.restore(resumed.plan.checkpoint())
        assert (await _record(db, resumed, pid))["code"] == "STEP_BLOCKED"
        async with db.session() as sql:
            step = await sql.get(PlanStep, (pid, "S1"))
            step.evidence = {**step.evidence, "requires_replan": True}
        fresh = _context(db)
        await _open(db, fresh, pid)
        assert (await _record(db, fresh, pid))["code"] == "STEP_BLOCKED"
        async with db.session() as sql:
            step = await sql.get(PlanStep, (pid, "S1"))
            assert step.status == "failed" and not step.evidence.get("reset_history")
            step.evidence = {**step.evidence, "requires_replan": False}
        assert (await _record(db, fresh, pid))["plan_status"] == "executing"
        async with db.session() as sql:
            step = await sql.get(PlanStep, (pid, "S1"))
            [entry] = step.evidence["reset_history"]
            assert entry["evidence"]["failure_reason"] == "broken"
            assert (await sql.get(Plan, pid)).finished_at is None


async def test_start_rechecks_repository_scope_and_dependencies(tmp_path):
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
    from ai_coding_harness.db.models import PlanRepository

    async with _database(tmp_path) as (db, _):
        _, pid = await _publish(db, _context(db))
        turn = _context(db)
        await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        async with db.session() as sql:
            (await sql.get(PlanStep, (pid, "S1"))).depends_on = ["missing"]
        assert (await _record(db, turn, pid))["code"] == "INVALID_PLAN_DEPENDENCIES"
        async with db.session() as sql:
            (await sql.get(PlanStep, (pid, "S1"))).depends_on = []
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="extra", url="https://gitee.com/owner/extra")
            extra = next(row for row in await list_bindings(sql, db.owner.db_id) if row.id != db.binding_id)
            sql.add(PlanRepository(plan_id=pid, session_repo_id=extra.id, position=2))
        assert (await _record(db, turn, pid))["code"] == "PLAN_REPOSITORY_MISMATCH"
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == "pending"


async def test_failure_is_global_across_repositories(tmp_path, monkeypatch):
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings

    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="extra", url="https://gitee.com/owner/extra")
            db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
        a, b = db.owner.repositories
        tools = _tools(db, db.owner.db_id, user_id=db.owner.user_id)
        pid = json.loads(await tools["create_plan"].ainvoke({
            "title": "two", "content": "independent",
            "steps": [{"step_id": name, "session_repo_id": key, "goal": name, "content_md": name,
                       "done_criteria": ["test"]} for name, key in (("A", a), ("B", b))],
        }))["plan_id"]
        assert "已发布" in await _status(tools, _context(db), pid, "publish")
        turn = _context(db)
        await _open(db, turn, pid)
        token = (await _record(db, turn, pid, "B", b))["execution_token"]
        failed = await _record(db, turn, pid, "B", b, "failed", execution_token=token,
                               failure_reason="conflict", requires_replan=True)
        assert failed["plan_status"] == "executing"
        token = (await _record(db, turn, pid, "A", a))["execution_token"]
        done = await _record(db, turn, pid, "A", a, "done", execution_token=token,
                             checks=[{"criterion": 1, "observation": "ok"}])
        assert done["plan_status"] == turn.opened_task["plan_status"] == "failed"
        assert turn.plan.confirmed_plan_id is None
        assert (await _record(db, turn, pid, "B", b))["code"] == "STEP_CLAIM_BLOCKED"

        revision = json.loads(await tools["create_plan"].ainvoke({
            "plan_id": pid, "steps": [{"step_id": "B", "content_md": "corrected"}],
        }, config=tool_config(_context(db))))
        assert revision["status"] == "failed" and revision["reset_steps"] == ["B"]
        retry = _context(db)
        opened = await _open(db, retry, pid)
        assert opened["task_id"] == turn.task_id and opened["plan_status"] == "failed"
        run = await _record(db, retry, pid, "B", b)
        assert run["plan_status"] == "executing"
        result = await _record(db, retry, pid, "B", b, "done", execution_token=run["execution_token"],
                               checks=[{"criterion": 1, "observation": "corrected test passed"}])
        assert result["plan_status"] == "done"
        assert all(row["pull_request_id"] is None for row in retry.opened_task["repositories"])
        await _deliver_completed_plan(db, monkeypatch, pid, turn.task_id)


async def _deliver_completed_plan(db, monkeypatch, pid, task_id):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ai_coding_harness.config import Settings
    from ai_coding_harness.tools import git
    from ai_coding_harness.tools.work_task import WorkTaskContext

    delivery = _context(db)
    await _invoke(db, delivery, "openWorkTask", target={"task_id": task_id})
    assert delivery.opened_task["plan_status"] == "done" and not delivery.plan.confirmed_plan_id
    monkeypatch.setattr(git, "reconcile_git", AsyncMock())
    rows = delivery.opened_task["repositories"]
    # Register B before A. Scheduling order is only a recommendation for PR creation.
    for number, row in enumerate(reversed(rows), 1):
        key = row["session_repo_id"]
        scoped = db.owner.for_repository(key)
        branch, sha = f"topic-{key}", str(number) * 40
        async with db.session() as sql:
            await dao.append_task_submission(
                sql, session=scoped, session_repo_id=key, plan_id=pid, task_id=task_id,
                commit_sha=sha, head_sha=sha, branch=branch, base_ref="main", summary="verified",
                changed_files=["src/change.py"], verification=["passed"],
            )
        remote = {
            "number": number, "state": "open", "html_url": f"{scoped.repo.web_url}/pulls/{number}",
            "head": {"ref": branch, "sha": sha}, "base": {"ref": "main"}, "title": "change",
        }
        client = SimpleNamespace(find_open_pull=AsyncMock(return_value=None), create_pr=AsyncMock(return_value=remote),
                                 get_pull=AsyncMock(return_value=remote))
        monkeypatch.setattr(git, "build_git_client", lambda *_, client=client: client)
        pr = next(tool for tool in git.build_pr_tools(
            Settings(_env_file=None), scoped.repo, database=db, session_id=scoped.db_id,
            work_task_ctx=WorkTaskContext(db, scoped),
        ) if tool.name == "create_pr")
        bound = TaskContext(scoped.db_id, key, row["worktree"], task_id=task_id, plan_id=pid,
                            branch=branch, base_ref="main", operation="deliver")
        delivery.bind_workspace(scoped, turn_context(task=bound).runtime)
        receipt = await pr.ainvoke({"task_id": task_id, "title": "change", "body": "passed"},
                                   config=tool_config(delivery))
        assert "PR 已创建" in receipt
        assert row["pull_request_id"] == delivery.task.pull_request_id and row["pr_state"] == "open"
        assert [r["pr_number"] for r in rows] == ([None, 1] if number == 1 else [2, 1])
        async with db.session() as sql:
            stages = await git.list_repository_stages(sql, session_id=scoped.db_id, plan_id=pid)
            assert {s.binding.id for s in stages if s.delivered} == {
                r["session_repo_id"] for r in rows if r["pr_number"]
            }
    async with db.session() as sql:
        task = await dao.get_task_by_plan(sql, session=db.owner, plan_id=pid)
        assert task.status == "active" and (await sql.get(Plan, pid)).status == "done"
        assert {r.pull_request_id for r in task.repositories} == {r["pull_request_id"] for r in rows}


async def test_open_and_claim_rollback_do_not_publish_state(tmp_path, monkeypatch):
    from ai_coding_harness.db.dao import structured_plans
    from ai_coding_harness.server.turn import work_task_service

    async with _database(tmp_path) as (db, _):
        _, pid = await _publish(db, _context(db))
        turn = _context(db)
        turn.events = Mock()

        def fail(*args, **kwargs):
            raise ValueError("cannot publish")

        with monkeypatch.context() as patch:
            patch.setattr(work_task_service, "task_descriptor", fail)
            assert (await _open(db, turn, pid))["code"] == "BINDING_FAILED"
        assert not turn.task_id and not turn.plan.confirmed_plan_id
        turn.events.plan_changed.assert_not_called()
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == "awaiting_confirmation"
            assert await dao.get_task_by_plan(sql, session=db.owner, plan_id=pid) is None
        await _open(db, turn, pid)
        start = structured_plans.start_attempt

        def fail_after_claim(plan, step, **kwargs):
            start(plan, step, **kwargs)
            assert plan.status == "executing" and step.execution_token
            fail()

        monkeypatch.setattr(structured_plans, "start_attempt", fail_after_claim)
        with pytest.raises(ValueError, match="cannot publish"):
            await _record(db, turn, pid)
        turn.events.plan_changed.assert_called_once_with(pid)
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == turn.opened_task["plan_status"] == "pending"
            step = await sql.get(PlanStep, (pid, "S1"))
            assert step.status == "pending" and step.execution_token is None
