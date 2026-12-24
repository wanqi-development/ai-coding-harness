"""End-to-end work target guards, local repairs and independent closure."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langgraph.types import Interrupt
from sqlalchemy import select

from ai_coding_harness.agent.turn_context import TurnRequest
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import Plan, PlanRepository, WorkTask
from ai_coding_harness.server.turn.continuation import TurnContinuation
from ai_coding_harness.server.turn.graph_runner import TurnGraphRunner
from ai_coding_harness.server.turn.records import TurnRecords
from tests.test_work_tasks import _database, _tool
from tests.turn_context import tool_config, turn_context


async def _attempt(db, context, **args):
    manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_repository=AsyncMock()))
    runner = TurnGraphRunner(manager=manager, approvals=None, records=TurnRecords(database=db), usage=None, database=db)
    graph = SimpleNamespace()
    item = Interrupt(value={"requirement": "test", **args}, id="bind")
    await runner._resume_after_workspace_binding(SimpleNamespace(context=context, terms=[]), graph, item)
    manager.workspaces.prepare_repository.assert_not_awaited()
    return json.loads(graph.graph_input.resume["bind"])


async def test_failed_resume_pins_task_across_restore_and_new_round(tmp_path):
    async with _database(tmp_path) as (db, user):
        async with db.session() as sql:
            sql.add(Plan(id=84, session_id=db.owner.db_id, format_version=2, status="done", content="done"))
            await sql.flush()
            sql.add(PlanRepository(plan_id=84, session_repo_id=db.binding_id, position=1))
            await sql.flush()
            task = await dao.create_work_task(
                sql, session=db.owner, session_repo_id=db.binding_id, plan_id=84, title="done",
                requirement_summary="existing", base_ref="main", branch="plan",
            )
        context = turn_context(TurnRequest(message=f"继续任务 #{task.id}"), session=db.owner)
        failed = await _attempt(db, context, task_id=task.id, operation="resume")
        assert failed["code"] == "PLAN_DONE" and context.binding_failed
        same = await _attempt(db, context, task_id=task.id, operation="execute")
        assert same["code"] == "PLAN_DONE"
        for other in ({"task_id": task.id + 1}, {"plan_id": 85}, {"pr_number": 22}):
            refused = await _attempt(db, context, **other, session_repo_id=db.binding_id)
            assert refused["code"] == "TARGET_MISMATCH"
        saved = {"runtime_state": {"work_target_binding_failed": True, "target_scope": context.target_scope.model_dump()}}
        restored = TurnContinuation(saved, None, {}).restore_context(db.owner, context.runtime, message="继续")
        for relation in ("new", "same", "unclear", None):
            refused = await _attempt(db, restored, session_repo_id=db.binding_id, relation=relation)
            assert refused["code"] == "TARGET_MISMATCH"
        direct = _tool(db, user, "openWorkTask")
        args = {"relation": "new", "requirement_summary": "unrelated"}
        assert "TARGET_MISMATCH" in await direct.ainvoke(args, config=tool_config(restored))
        async with db.session() as sql:
            assert list(await sql.scalars(select(WorkTask.id))) == [task.id]
        fresh = turn_context(TurnRequest(message="修改文档"), session=db.owner)
        created = json.loads(await direct.ainvoke(args, config=tool_config(fresh)))
        assert created["task_id"] != task.id


async def test_failed_unknown_target_and_legacy_checkpoint_cannot_create(tmp_path):
    async with _database(tmp_path) as (db, _):
        context = turn_context(session=db.owner)
        await _attempt(db, context, task_id=999)
        result = await _attempt(db, context, session_repo_id=db.binding_id, relation="new")
        assert result["code"] == "TARGET_MISMATCH"
        saved = {"runtime_state": {"work_target_binding_failed": True}}
        legacy = TurnContinuation(saved, None, {}).restore_context(db.owner, context.runtime, message="继续")
        result = await _attempt(db, legacy, session_repo_id=db.binding_id, relation="same")
        assert result["code"] == "TARGET_MISMATCH"
