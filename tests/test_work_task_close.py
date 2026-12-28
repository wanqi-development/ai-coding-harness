"""Independent task closure, terminal guards and tool-batch exclusion."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.turn_context import TurnRequest
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import ExecutionRun, Plan, TurnInterrupt, WorkTask
from ai_coding_harness.observability.tool_audit_policy import tool_evidence
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.output_run_context import current_execution_id
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.tools.register import build_main_tools
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.test_work_tasks import _database
from tests.turn_context import tool_config, turn_context


async def _task(db):
    async with db.session() as sql:
        task = await dao.create_work_task(sql, session=db.owner, session_repo_id=db.binding_id,
                                          title="target", requirement_summary="target")
        return task.id


def _tools(db, session=None, **kwargs):
    return {t.name: t for t in build_work_task_tools(WorkTaskContext(db, session or db.owner, **kwargs))}


async def test_unbound_closure_is_idempotent_and_preserves_other_tasks(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        task_id, other_id = await _task(db), await _task(db)
        owner = replace(db.owner, _target_id=None)
        context = turn_context(TurnRequest(message=f"关闭任务 #{task_id}，不要删除工作区"), session=owner)
        cleanup = AsyncMock(side_effect=[RuntimeError("unavailable"), None])
        monkeypatch.setattr("ai_coding_harness.tools.work_task.discard_task_credentials", cleanup)
        close = _tools(db, owner, temporary_credentials=object())["closeWorkTask"]
        args = {"task_id": task_id, "reason": "用户要求关闭遗留任务"}
        first = json.loads(await close.ainvoke(args, config=tool_config(context)))
        assert first["ok"] and first["status"] == "closed"
        assert first["credentials_cleanup_requested"] is False
        second = json.loads(await close.ainvoke(args, config=tool_config(context)))
        assert second["credentials_cleanup_requested"] is True
        assert first["finished_at"] == second["finished_at"]
        assert first["updated_at"] == second["updated_at"]
        assert context.task is None
        async with db.session() as sql:
            assert (await sql.get(WorkTask, other_id)).status == "active"
            with pytest.raises(TypeError, match="status"):
                await dao.update_work_task(sql, session=owner,
                                           task_id=task_id, status="active")


async def test_only_coding_main_gets_unbound_closure_tool(tmp_path):
    async with _database(tmp_path) as (db, _):
        owner = replace(db.owner, _target_id=None)
        runtime = SimpleNamespace(backend=SimpleNamespace())
        search, fetch = SimpleNamespace(name="search"), SimpleNamespace(name="fetch")
        for form in ("orchestrate", "qa", "plan"):
            tools = build_main_tools(Settings(_env_file=None), search, fetch, owner, runtime, form=form, database=db)
            assert ("closeWorkTask" in {t.name for t in tools}) == (form == "orchestrate")


@pytest.mark.parametrize("message", [
    "继续处理", "任务 #999 是背景，现在关闭当前目标",
    "为什么之前关闭失败？这次直接关闭已确认的任务", "Close the previously selected task",
])
async def test_closure_uses_structured_task_id_independently_of_wording(tmp_path, message):
    async with _database(tmp_path) as (db, _):
        task_id, other_id = await _task(db), await _task(db)
        context = turn_context(TurnRequest(message=message), session=db.owner)
        result = json.loads(await _tools(db)["closeWorkTask"].ainvoke(
            {"task_id": task_id, "reason": "用户已确认关闭该任务"}, config=tool_config(context),
        ))
        assert result["ok"] and result["task_id"] == task_id
        async with db.session() as sql:
            assert (await sql.get(WorkTask, task_id)).status == "closed"
            assert (await sql.get(WorkTask, other_id)).status == "active"


async def test_closure_enforces_user_session_and_terminal_write_guards(tmp_path):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        for owner in (replace(db.owner, user_id=999), replace(db.owner, db_id=999)):
            async with db.session() as sql:
                assert await dao.close_work_task(sql, session=owner, task_id=task_id) is None
        async with db.session() as sql:
            await dao.close_work_task(sql, session=db.owner, task_id=task_id)
        async with db.session() as sql:
            with pytest.raises(ValueError, match="已结束任务"):
                await dao.append_task_submission(
                    sql, session=db.owner, session_repo_id=db.binding_id, task_id=task_id,
                    commit_sha="a" * 40, head_sha="a" * 40, branch="task", base_ref="main",
                    summary="late",
                )


@pytest.mark.parametrize("blocker", ["pr", "execution", "approval"])
async def test_closure_blockers(tmp_path, blocker):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        now = datetime.now(UTC)
        async with db.session() as sql:
            task = await sql.get(WorkTask, task_id)
            sql.add(Plan(id=84, session_id=db.owner.db_id, content="ongoing", status="executing"))
            await sql.flush()
            task.plan_id = 84
            if blocker == "pr":
                pull = await dao.upsert_pull_request(sql, platform="gitee", owner="owner", repo="repo",
                                                     number=7, state="open", source=dao.PR_SOURCE_AGENT)
                (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).repositories[0].pull_request_id = pull.id
            elif blocker == "execution":
                sql.add(ExecutionRun(id="other", session_id=db.owner.db_id, thread_id="thread", run_id="other",
                                     execution_type="chat", status="running", created_at=now))
            else:
                sql.add(TurnInterrupt(id="paused", session_id=db.owner.db_id, execution_id="paused",
                                      run_id="paused", thread_id="thread", kind="git_approval", status="pending",
                                      request_hash="a" * 64, payload={}, expires_at=now + timedelta(minutes=5)))
        async with db.session() as sql:
            with pytest.raises(ValueError):
                await dao.close_work_task(sql, session=db.owner, task_id=task_id)
            assert (await sql.get(WorkTask, task_id)).status == "active"
            assert (await sql.get(Plan, 84)).status == "executing"


@pytest.mark.parametrize("status", ["pending", "executing", "failed", "done", "closed"])
async def test_close_plan_atomic_and_irreversible(tmp_path, status):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        async with db.session() as sql:
            sql.add(Plan(id=84, session_id=db.owner.db_id, content="plan", status=status))
            await sql.flush()
            (await sql.get(WorkTask, task_id)).plan_id = 84
        with pytest.raises(RuntimeError):
            async with db.session() as sql:
                await dao.close_work_task(sql, session=db.owner, task_id=task_id)
                raise RuntimeError("rollback")
        async with db.session() as sql:
            assert (await sql.get(Plan, 84)).status == status
            assert (await sql.get(WorkTask, task_id)).status == "active"
            await dao.close_work_task(sql, session=db.owner, task_id=task_id)
        async with db.session() as sql:
            assert (await sql.get(WorkTask, task_id)).finished_at
            assert (await sql.get(Plan, 84)).status == ("done" if status == "done" else "closed")
            if status != "done":
                assert not await dao.set_plan_status(sql, 84, "executing", session_id=db.owner.db_id)


def test_update_schema_only_accepts_metadata():
    from ai_coding_harness.tools.work_task import UpdateWorkTaskArgs

    for args in ({}, {"title": " "}, {"current_summary": " "}, {"status": "closed", "title": "t"},
                 {"requirement_summary": "new", "title": "t"}):
        with pytest.raises(ValueError):
            UpdateWorkTaskArgs(task_id=1, **args)


async def test_current_execution_is_allowed_and_bound_write_access_is_revoked(tmp_path):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        async with db.session() as sql:
            sql.add(ExecutionRun(id="current", session_id=db.owner.db_id, thread_id="thread", run_id="run",
                                 execution_type="chat", status="running", created_at=datetime.now(UTC)))
        task = TaskContext(db.owner.db_id, db.binding_id, "/repo", task_id=task_id)
        context = turn_context(TurnRequest(message=f"关闭任务 #{task_id}"), task=task, session=db.owner)
        token = current_execution_id.set("current")
        try:
            result = json.loads(await _tools(db)["closeWorkTask"].ainvoke(
                {"task_id": task_id, "reason": "done"}, config=tool_config(context),
            ))
        finally:
            current_execution_id.reset(token)
        assert result["ok"] and context.task_closed
        assert context.workspace.task_payload()["status"] == "closed"


async def test_concurrent_closure_keeps_one_finished_timestamp(tmp_path):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)

        async def close():
            async with db.session() as sql:
                task = await dao.close_work_task(sql, session=db.owner, task_id=task_id)
                return task.finished_at

        first, second = await asyncio.gather(close(), close())
        assert first == second


@pytest.mark.parametrize("status", ["closed", "merged"])
async def test_terminal_task_keeps_status_and_allows_metadata_updates(tmp_path, status):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        finished = datetime.now(UTC)
        async with db.session() as sql:
            task = await sql.get(WorkTask, task_id)
            task.status, task.finished_at = status, finished
        async with db.session() as sql:
            task = await dao.close_work_task(sql, session=db.owner, task_id=task_id)
            assert task.status == status and task.finished_at == finished
        async with db.session() as sql:
            task = await dao.update_work_task(sql, session=db.owner,
                                               task_id=task_id, current_summary="补充历史摘要")
            assert task.current_summary == "补充历史摘要"
            assert task.status == status and task.finished_at == finished


@pytest.mark.parametrize("name", ["closeWorkTask", "execute", "task", "openWorkTask", "recoverTaskBranch"])
@pytest.mark.parametrize("exclusive", ["closeWorkTask", "recoverTaskBranch"])
async def test_closure_batch_cannot_run_with_binding_or_writes(name, exclusive):
    close = {"name": exclusive, "args": {"task_id": 17, "reason": "requested"}, "id": "close"}
    other = {"name": name, "args": {}, "id": "other"}
    batch = [close, other]
    handler = AsyncMock()
    for call in batch:
        result = await BoundaryMiddleware(policy_for("orchestrate")).awrap_tool_call(ToolCallRequest(
            tool_call=call, tool=None, state={"messages": [AIMessage(content="", tool_calls=batch)]}, runtime=None,
        ), handler)
        assert result.status == "error"
    handler.assert_not_called()


def test_closure_audit_records_reason_and_business_failure():
    for ok, expected in ((False, "rejected"), (True, "success")):
        result = ToolMessage(content=json.dumps({"ok": ok, "task_id": 17, "status": "closed"}), tool_call_id="close")
        status, detail, full = tool_evidence("closeWorkTask", {"task_id": 17, "reason": "requested"},
                                             result, (), call_id="close")
        assert status == expected and detail["input"]["reason"] == "requested"
        assert full["input"]["task_id"] == 17


async def test_closed_unmerged_pull_keeps_task_in_archive_scope(tmp_path):
    from ai_coding_harness.server.session_archive import unfinished_session_tasks

    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        async with db.session() as sql:
            pull = await dao.upsert_pull_request(sql, platform="gitee", owner="owner", repo="repo",
                                                 number=7, state="closed", source=dao.PR_SOURCE_AGENT)
            task = await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)
            task.repositories[0].pull_request_id = pull.id
        async with db.session() as sql:
            task, = await unfinished_session_tasks(sql, session_id=db.owner.db_id, user_id=db.owner.user_id)
            assert task.id == task_id and task.status == "active"


@pytest.mark.parametrize("status", ["executing", "done"])
async def test_only_actual_plan_closure_notifies_once(tmp_path, status):
    async with _database(tmp_path) as (db, _):
        task_id = await _task(db)
        async with db.session() as sql:
            sql.add(Plan(id=84, session_id=db.owner.db_id, content="plan", status=status))
            await sql.flush()
            (await sql.get(WorkTask, task_id)).plan_id = 84
        owner = replace(db.owner, _target_id=None)
        turn = turn_context(TurnRequest(message="关闭任务"), session=owner)
        close = _tools(db, owner)["closeWorkTask"]
        for _ in range(2):
            receipt = await close.ainvoke({"task_id": task_id, "reason": "用户要求关闭"}, config=tool_config(turn))
            assert json.loads(receipt)["status"] == "closed"
        assert [e["plan_id"] for e in turn.events.drain()] == ([84] if status == "executing" else [])
