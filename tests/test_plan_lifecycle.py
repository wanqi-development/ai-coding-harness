"""Exercise plan authorization through the actual task and plan tools."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import Plan, PlanStep
from tests.test_structured_plans import _tools
from tests.test_work_tasks import _context, _database, _invoke
from tests.turn_context import tool_config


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


async def test_confirm_open_start_without_checkout(tmp_path):
    async with _database(tmp_path) as (db, _):
        publisher = _context(db)
        tools, pid = await _publish(db, publisher)
        turn = _context(db)
        await tools["getPlanReference"].ainvoke({"plan_id": pid}, config=tool_config(turn))
        assert "已更新为 pending" in await _status(tools, turn, pid, "confirm")
        assert "已处于 pending" in await _status(tools, turn, pid, "confirm")
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "TASK_REQUIRED"
        opened = await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        assert not opened["repositories"][0]["prepared"]
        assert "已更新为 executing" in await _status(tools, turn, pid, "start")
        assert "已处于 executing" in await _status(tools, turn, pid, "start")
        assert turn.workspace is None


async def test_open_before_confirmation_is_inert(tmp_path):
    async with _database(tmp_path) as (db, _):
        turn = _context(db)
        tools, pid = await _publish(db, turn)
        opened = await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        assert opened["plan_id"] == pid
        turn.plan = PlanState.restore(turn.plan.checkpoint())
        assert json.loads(await _status(tools, turn, pid, "confirm"))["code"] == "PLAN_CONFIRMATION_REQUIRED"
        assert json.loads(await _status(tools, turn, pid, "start"))["ok"] is False
        async with db.session() as sql:
            assert await dao.plan_status(sql, session_id=db.owner.db_id, plan_id=pid) == "awaiting_confirmation"
        turn = _context(db)
        assert (await _invoke(db, turn, "openWorkTask", target={"plan_id": pid}))["task_id"] == opened["task_id"]
        assert "已更新为 pending" in await _status(tools, turn, pid, "confirm")
        turn.plan = PlanState.restore(turn.plan.checkpoint())
        assert "已更新为 executing" in await _status(tools, turn, pid, "start")


async def test_revision_invalidates_confirmation_and_cannot_be_reapproved_in_turn(tmp_path):
    async with _database(tmp_path) as (db, _):
        tools, pid = await _publish(db, _context(db))
        old = _context(db)
        editor = _context(db)
        await tools["create_plan"].ainvoke({"plan_id": pid, "title": "修订"}, config=tool_config(editor))
        assert json.loads(await _status(tools, old, pid, "confirm"))["code"] == "PLAN_CHANGED"
        editor.restore_qa_view()
        assert json.loads(await _status(tools, editor, pid, "confirm"))["code"] == "PLAN_CONFIRMATION_REQUIRED"
        turn = _context(db)
        assert "已更新为 pending" in await _status(tools, turn, pid, "confirm")
        await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        async with db.session() as sql:
            (await sql.get(Plan, pid)).updated_at = datetime.now(UTC)
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "PLAN_CHANGED"
        revised = json.loads(await tools["create_plan"].ainvoke(
            {"plan_id": pid, "title": "再次修订"}, config=tool_config(turn),
        ))
        assert revised["status"] == "awaiting_confirmation"
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "PLAN_CONFIRMATION_REQUIRED"


async def test_confirmation_checks_session_and_start_checks_opened_task(tmp_path):
    async with _database(tmp_path) as (db, uid):
        tools, pid = await _publish(db, _context(db))
        turn = _context(db)
        turn.session = SimpleNamespace(db_id=db.owner.db_id, user_id=uid + 1)
        assert json.loads(await _status(tools, turn, pid, "confirm"))["code"] == "SESSION_MISMATCH"
        forged = _tools(db, db.owner.db_id, user_id=uid + 1)
        assert json.loads(await _status(forged, turn, pid, "confirm"))["code"] == "PLAN_NOT_FOUND"
        turn = _context(db)
        assert "已更新为 pending" in await _status(tools, turn, pid, "confirm")
        await _invoke(db, turn, "openWorkTask", target={
            "document": {"session_repo_ids": [db.binding_id], "requirement": "文档"},
        })
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "TASK_MISMATCH"
        turn = _context(db)
        await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        turn.binding_failed = True
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "TASK_REQUIRED"
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == "pending"


@pytest.mark.parametrize("terminal", ["done", "closed", "superseded"])
async def test_terminal_plan_stays_terminal(tmp_path, terminal):
    async with _database(tmp_path) as (db, _):
        tools, pid = await _publish(db, _context(db))
        async with db.session() as sql:
            await dao.set_plan_status(sql, pid, terminal, session_id=db.owner.db_id)
        turn = _context(db)
        for action in ("start", "retry", "confirm"):
            assert json.loads(await _status(tools, turn, pid, action))["code"] == "INVALID_PLAN_STATE"


async def test_retry_preserves_failure_budget_and_replan_requirement(tmp_path):
    async with _database(tmp_path) as (db, _):
        tools, pid = await _publish(db, _context(db))
        turn = _context(db)
        opened = await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        async with db.session() as sql:
            await dao.set_plan_status(sql, pid, "failed", session_id=db.owner.db_id)
            step = await sql.get(PlanStep, (pid, "S1"))
            step.status = "failed"
            step.evidence = {"failure_run": turn.retry_scope, "failures": 3, "failure_reason": "broken"}
        resumed = _context(db)
        resumed.retry_scope = turn.retry_scope
        await _invoke(db, resumed, "openWorkTask", target={"task_id": opened["task_id"]})
        assert json.loads(await _status(tools, resumed, pid, "retry"))["code"] == "RETRY_LIMIT"
        async with db.session() as sql:
            step = await sql.get(PlanStep, (pid, "S1"))
            step.evidence = {**step.evidence, "requires_replan": True}
        fresh = _context(db)
        assert json.loads(await _status(tools, fresh, pid, "retry"))["code"] == "TASK_REQUIRED"
        await _invoke(db, fresh, "openWorkTask", target={"plan_id": pid})
        assert json.loads(await _status(tools, fresh, pid, "retry"))["code"] == "STEP_BLOCKED"
        async with db.session() as sql:
            step = await sql.get(PlanStep, (pid, "S1"))
            assert step.status == "failed" and not step.evidence.get("reset_history")
            step.evidence = {**step.evidence, "requires_replan": False}
        assert "已更新为 pending" in await _status(tools, fresh, pid, "retry")
        assert "已处于 pending" in await _status(tools, fresh, pid, "retry")
        assert "已更新为 executing" in await _status(tools, fresh, pid, "start")
        async with db.session() as sql:
            step = await sql.get(PlanStep, (pid, "S1"))
            [entry] = step.evidence["reset_history"]
            assert entry["evidence"]["failure_reason"] == "broken"
            assert (await dao.get_task_by_plan(sql, session=db.owner, plan_id=pid)).status == "active"


async def test_start_rechecks_repository_scope_and_dependencies(tmp_path):
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
    from ai_coding_harness.db.models import PlanRepository

    async with _database(tmp_path) as (db, _):
        tools, pid = await _publish(db, _context(db))
        turn = _context(db)
        assert "已更新为 pending" in await _status(tools, turn, pid, "confirm")
        await _invoke(db, turn, "openWorkTask", target={"plan_id": pid})
        async with db.session() as sql:
            (await sql.get(PlanStep, (pid, "S1"))).depends_on = ["missing"]
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "INVALID_PLAN_DEPENDENCIES"
        async with db.session() as sql:
            (await sql.get(PlanStep, (pid, "S1"))).depends_on = []
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="extra", url="https://gitee.com/owner/extra")
            extra = next(row for row in await list_bindings(sql, db.owner.db_id) if row.id != db.binding_id)
            sql.add(PlanRepository(plan_id=pid, session_repo_id=extra.id, position=2))
        assert json.loads(await _status(tools, turn, pid, "start"))["code"] == "PLAN_REPOSITORY_MISMATCH"
        async with db.session() as sql:
            assert (await sql.get(Plan, pid)).status == "pending"
