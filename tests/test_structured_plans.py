from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import Field

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.middleware.plan_step_context import PlanStepContextMiddleware
from ai_coding_harness.agent.profiles import PLAN_FORM, profile_for
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.api.routes import sessions as session_routes
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao.git_approvals import REQUEST_PLAN_CLOSE
from ai_coding_harness.db.dao.structured_plans import validate_dependencies
from ai_coding_harness.db.models import AgentSession, PlanStep
from ai_coding_harness.db.standalone_schema import repair_standalone_schema
from ai_coding_harness.sandbox.wsl import WslSandboxProvider
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.server.turn.common import load_plan_payload
from ai_coding_harness.server.turn.records import TurnRecords
from ai_coding_harness.session.manager import Session, SessionManager, SessionRuntime
from ai_coding_harness.tools.plan import PlanContext, build_plan_tools
from ai_coding_harness.tools.web_search import build_web_search_tool
from tests.agent_middleware import graph_middleware
from tests.test_plan_events import FAKE_SETTINGS


@pytest.fixture
async def plans(tmp_path):
    database = Database(Settings(
        _env_file=None, deployment_mode="standalone", sqlite_path=str(tmp_path / "plans.sqlite3"),
    ))
    await database.prepare()
    async with database.session() as db:
        sessions = [AgentSession(public_id=uuid.uuid4()) for _ in range(2)]
        db.add_all(sessions)
        await db.flush()
        session_id, other_id = [row.id for row in sessions]
    try:
        yield database, session_id, other_id
    finally:
        await database.dispose()


def _tools(database, session_id):
    return {
        tool.name: tool
        for tool in build_plan_tools(database, PlanContext(session_id, "team", "project"))
    }


class _PlanningModel(BaseChatModel):
    replies: list[AIMessage]
    prompts: list[list[BaseMessage]] = Field(default_factory=list)

    def _get_ls_params(self, **kwargs):
        return {"ls_provider": "openai"}

    @property
    def _llm_type(self) -> str:
        return "scripted-planning"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.prompts.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])


def _call(name: str, call_id: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": args}])


def _close_test_manager(database):
    manager = SimpleNamespace(_db=database, _checkpointer=InMemorySaver())
    manager.thread_id = lambda _: "plan-session"
    manager.plan_close_graph = lambda session: SessionManager.plan_close_graph(manager, session)
    return manager


async def _create_close_test_plan(database, session_id, status):
    tools = _tools(database, session_id)
    await tools["createPlanDraft"].ainvoke({
        "title": "可关闭的方案", "content": "实施细节",
        "steps": [{"step_id": "S1", "goal": "保留步骤记录"}],
    })
    async with database.session() as db:
        if status != "draft":
            await dao.set_plan_status(db, 1, status, session_id=session_id)
        await dao.add_record(db, session_id=session_id, type="plan", ref_id=1, content="方案卡片")


@pytest.mark.parametrize(("status", "admitted", "choice", "final_status"), [
    ("executing", False, None, "executing"),
    ("executing", True, "allow", "closed"),
    ("failed", True, "deny", "failed"),
    ("draft", True, "allow", "closed"),
    ("failed", True, "forged", "failed"),
    ("failed", True, "changed", "done"),
])
async def test_delete_plan_requires_confirmed_interrupt(plans, status, admitted, choice, final_status):
    database, session_id, _ = plans
    await _create_close_test_plan(database, session_id, status)
    session = SimpleNamespace(db_id=session_id, repo=SimpleNamespace(owner="team", repo="project"))
    graph = _close_test_manager(database).plan_close_graph(session)
    state = TurnState()
    config = {"configurable": {
        "thread_id": "plan-session", "allow_stopped_plan_close": admitted, "turn_state": state,
    }}
    result = await graph.ainvoke({"messages": [_call("deletePlan", "delete-plan", plan_id=1)]}, config)
    snapshot = await graph.aget_state(config)
    if choice is None:
        assert not snapshot.interrupts
        assert "请先结束执行" in result["messages"][-1].text
    else:
        [pending] = snapshot.interrupts
        assert pending.value["kind"] == "plan_delete"
        assert pending.value["details"]["plan_title"] == "可关闭的方案"
        approval_id = pending.value["approval_id"]
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session_id, plan_id=1)
            assert plan.status == status
            if choice == "changed":
                await dao.set_plan_status(db, 1, "done", session_id=session_id)
            if choice != "forged":
                await dao.resolve_approval(
                    db, session_id=session_id, approval_id=approval_id,
                    choice="allow" if choice == "changed" else choice,
                )
        result = await graph.ainvoke(Command(resume={pending.id: {
            "approval_id": approval_id, "choice": "deny" if choice == "deny" else "allow",
        }}), config)
        assert not (await graph.aget_state(config)).interrupts
    async with database.session() as db:
        plan = await dao.get_plan(db, session_id=session_id, plan_id=1)
        step = await db.get(PlanStep, (1, "S1"))
        assert plan.status == final_status and plan.content == "实施细节"
        assert step is not None and step.goal == "保留步骤记录"
        assert await dao.plan_record_exists(db, session_id=session_id, plan_id=1) == (final_status != "closed")
    assert state.closed_plan_ids == ([1] if final_status == "closed" else [])
    if final_status == "closed":
        assert "已删除" in result["messages"][-1].text


async def test_closing_git_paused_plan_requires_separate_confirmation(plans):
    database, session_id, _ = plans
    await _create_close_test_plan(database, session_id, "executing")
    session = SimpleNamespace(
        db_id=session_id, repo=SimpleNamespace(owner="team", repo="project", token=""),
    )

    service = HarnessService(
        settings=Settings(_env_file=None),
        manager=_close_test_manager(database),
        database=database,
    )
    async with database.session() as db:
        row = await dao.create_or_get_approval(
            db, session_id=session_id, request_hash="git-request", tool_call_id="git-tool",
            command="git reset --hard", action="reset", risk="discard_worktree",
            options=[{"id": "deny", "label": "拒绝"}], details={},
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        git_id = row.id
    pending_git = await service._approval_store.bind_interrupt(session, git_id, "git-interrupt", state={"plan_id": 1})
    assert any(option["id"] == REQUEST_PLAN_CLOSE for option in pending_git["options"])

    for choice in ("deny", "allow"):
        request_events = [event async for event in service.resume_git_approval(session, git_id, REQUEST_PLAN_CLOSE)]
        plan_approval = request_events[0]["approval"]
        assert plan_approval["kind"] == "plan_delete"
        assert plan_approval["approval_id"] != git_id
        assert (await service.pending_git_approval(session))["approval_id"] == plan_approval["approval_id"]
        async with database.session() as db:
            assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "executing"
        answer_events = [event async for event in service.resume_git_approval(
            session, plan_approval["approval_id"], choice,
        )]
        if choice == "deny":
            assert any(event.get("approval", {}).get("approval_id") == git_id for event in answer_events)
        else:
            assert {"type": "plan_closed", "plan_id": 1} in answer_events
            assert await service.pending_git_approval(session) is None

    async with database.session() as db:
        row = await dao.get_approval(db, session_id=session_id, approval_id=git_id)
        assert row.status == "terminated"
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "closed"
    sideload = [event async for event in service.resume_git_approval(session, git_id, "allow")]
    assert sideload[0]["type"] == "error"


async def test_plan_delete_resumes_through_turn_approval(plans):
    database, session_id, _ = plans
    await _create_close_test_plan(database, session_id, "executing")
    profile = profile_for("plan")
    plan_model = _PlanningModel(replies=[
        _call("deletePlan", "delete", plan_id=1),
        AIMessage(content="方案已关闭。"),
    ])
    delete_plan = _tools(database, session_id)["deletePlan"]
    manager = _close_test_manager(database)
    graph = build_agent(
        model=plan_model, backend=None, tools=[delete_plan], store=None,
        checkpointer=manager._checkpointer, system_prompt="方案维护",
        middleware=graph_middleware("main", plan_model, profile=profile),
    )
    runtime = SimpleNamespace(backend=None)

    async def ensure_runtime(_session):
        return runtime

    def get_agent(_runtime, _session, selected_profile):
        assert selected_profile == profile
        return graph

    manager.ensure_runtime = ensure_runtime
    manager.get_agent = get_agent
    settings = FAKE_SETTINGS.model_copy(update={"agent_models": {
        **FAKE_SETTINGS.agent_models,
        "plan": replace(FAKE_SETTINGS.agent_models["plan"], model="plan-model"),
    }})
    service = HarnessService(settings=settings, manager=manager, database=database)
    session = SimpleNamespace(
        db_id=session_id, public_id=str(uuid.uuid4()),
        repo=SimpleNamespace(owner="team", repo="project", token=""),
    )
    before = [event async for event in service._executor.execute(
        session, runtime, "关闭方案 #1", "plan", (), state=TurnState(),
    )]
    [approval] = [event["approval"] for event in before if event["type"] == "approval"]
    assert approval["kind"] == "plan_delete"
    assert before[-1] == {"type": "done", "paused": True}
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "executing"
        row = await dao.get_approval(db, session_id=session_id, approval_id=approval["approval_id"])
        assert row.details["_turn"]["intent"] == "plan"

    after = [event async for event in service.resume_git_approval(session, approval["approval_id"], "allow")]
    assert {"type": "plan_closed", "plan_id": 1} in after
    usage = [event["usage"] for event in after if event["type"] == "usage"][-1]
    assert usage["model"] == "plan-model"
    assert usage["tool_calls"] == 1 and usage["calls_by_role"] == {"main": (2, 1)}
    assert await service.pending_git_approval(session) is None
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "closed"


async def test_planner_returns_summary_and_preserves_prior_tool_history(plans, caplog):
    database, session_id, _ = plans
    tools = _tools(database, session_id)
    draft = "SENTINEL_DRAFT_CONTENT"
    detail = "SENTINEL_STEP_DETAIL"
    receipt = "方案 9 状态已更新为 executing。"
    child_reply = "方案 #1 已发布，待确认。核对支付状态后再实施。"
    planner = _PlanningModel(replies=[
        _call("createPlanDraft", "draft", title="支付改造", content=draft,
              steps=[{"step_id": "S1", "goal": "核对状态"}]),
        _call("savePlanSteps", "details", plan_id=1,
              steps=[{"step_id": "S1", "content_md": detail, "done_criteria": ["达标"]}]),
        _call("publishPlan", "publish", plan_id=1),
        AIMessage(content=child_reply),
    ])
    main = _PlanningModel(replies=[
        _call("write_todos", "todo", todos=[{"content": "拟定方案", "status": "in_progress"}]),
        _call("task", "plan", subagent_type="planner", description="制定支付改造方案"),
        AIMessage(content="方案已发布，请确认实施 #1。"),
        AIMessage(content="继续讨论方案。"),
    ])
    profile = profile_for("coding")
    graph = build_agent(
        model=main, backend=None, tools=[], store=None, checkpointer=InMemorySaver(),
        system_prompt="只规划",
        middleware=graph_middleware("main", main, profile=profile),
        subagents=build_subagents(
            tools_by_role={"planner": [
                tools[name] for name in (
                    "createPlanDraft", "savePlanSteps", "publishPlan",
                )
            ]},
            model_for=lambda _role: planner,
            middleware_for=lambda role, model: graph_middleware(role, model, profile=profile),
        ),
    )
    state = TurnState(work_task_payload={"task_id": 1})
    config = {"configurable": {
        "thread_id": "plan-session",
        "turn_state": state,
        "log_outer_turn_calls": True,
    }}
    old = _call("updatePlanStatus", "prior", plan_id=9, status="executing")
    with caplog.at_level(logging.INFO, logger="ai_coding_harness.agent.middleware.logging"):
        result = await graph.ainvoke({"messages": [
            HumanMessage("旧方案"), old,
            ToolMessage(receipt, name="updatePlanStatus", tool_call_id="prior"),
            HumanMessage("只出新方案"),
        ]}, config=config)
    assert state.accounting.calls_by_role == {"main": (3, 2), "planner": (4, 3)}
    [summary] = [record.message for record in caplog.records if "本轮调用汇总" in record.message]
    assert "模型 7 次 · 工具 5 次" in summary
    config["configurable"]["turn_state"] = TurnState()
    await graph.ainvoke({"messages": [HumanMessage("继续讨论")]}, config=config)

    transitions = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    brief = next(message for message in transitions if message.tool_call_id == "plan")
    assert brief.content == child_reply
    assert draft in repr(planner.prompts) and detail in repr(planner.prompts)
    history = main.prompts[-1]
    prior = next(m for m in history if isinstance(m, ToolMessage) and m.tool_call_id == "prior")
    assert prior.content == receipt
    assert any(call["args"] == {"plan_id": 9, "status": "executing"}
               for m in history if isinstance(m, AIMessage) for call in m.tool_calls)
    assert child_reply in repr(history) and draft not in repr(history) and detail not in repr(history)
    assert detail in await tools["getPlan"].ainvoke({"plan_id": 1})
    assert detail not in await tools["getPlanReference"].ainvoke({"plan_id": 1})


async def test_revise_draft_preserves_saved_content_and_rejects_invalid_edits(plans):
    database, session_id, other_id = plans
    tools = _tools(database, session_id)
    created = await tools["createPlanDraft"].ainvoke({
        "title": "原始草稿", "content": "原约束", "parallel_execution": True,
        "steps": [
            {"step_id": "S1", "goal": "接口"},
            {"step_id": "S2", "goal": "实现", "depends_on": ["S1"], "write_scope": ["src/"]},
            {"step_id": "S3", "goal": "补充"},
        ],
    })
    plan_id = int(re.search(r"plan_id=(\d+)", created)[1])
    selected = {"plan_id": plan_id}
    await tools["savePlanSteps"].ainvoke({
        **selected, "steps": [{"step_id": "S2", "content_md": "已保存正文", "done_criteria": ["验证"]}],
    })
    assert "未找到本会话" in await _tools(database, other_id)["revisePlan"].ainvoke(selected)
    assert "引用了不存在的步骤" in await tools["revisePlan"].ainvoke({
        **selected, "title": "这次无效", "remove_step_ids": ["S1"],
    })
    assert "不能包含通配符" in await tools["revisePlan"].ainvoke({
        **selected, "steps": [{"step_id": "S2", "write_scope": ["src/*"]}],
    })
    draft = json.loads(await tools["getPlanDraft"].ainvoke(selected))
    assert draft["title"] == "原始草稿"
    assert [step["step_id"] for step in draft["steps"]] == ["S1", "S2", "S3"]

    result = json.loads(await tools["revisePlan"].ainvoke({
        **selected, "title": "更新标题", "content": "新约束", "remove_step_ids": ["S3"],
        "steps": [
            {"step_id": "S2", "goal": "新目标", "depends_on": [], "write_scope": []},
            {"step_id": "S4", "goal": "新步骤", "depends_on": ["S1"]},
        ],
    }))
    assert result["plan_id"] == plan_id
    assert result["replaces_plan_id"] is None
    assert result["updated_fields"] == ["title", "content"]
    assert result["updated_steps"] == ["S2", "S4"]
    assert result["removed_steps"] == ["S3"]
    assert result["missing"] == ["S1", "S4"]
    draft = json.loads(await tools["getPlanDraft"].ainvoke(selected))
    assert (draft["title"], draft["content"]) == ("更新标题", "新约束")
    assert [step["step_id"] for step in draft["steps"]] == ["S1", "S2", "S4"]
    assert draft["steps"][1] == {
        "step_id": "S2", "goal": "新目标", "depends_on": [], "write_scope": [], "status": "pending",
    }
    async with database.session() as db:
        step = await db.get(PlanStep, (plan_id, "S2"))
        assert (step.content_md, step.done_criteria) == ("已保存正文", ["验证"])


async def _published_revision_fixture(database, session_id):
    tools = _tools(database, session_id)
    await tools["createPlanDraft"].ainvoke({
        "title": "原方案", "content": "保留约束", "parallel_execution": True,
        "steps": [
            {"step_id": "S1", "goal": "接口", "write_scope": ["src/api.py"]},
            {"step_id": "S2", "goal": "更新实现", "depends_on": ["S1"]},
            {"step_id": "S3", "goal": "后续", "depends_on": ["S2"]},
        ],
    })
    await tools["savePlanSteps"].ainvoke({
        "plan_id": 1, "steps": [
            {"step_id": step_id, "content_md": f"原正文 {step_id}", "done_criteria": ["测试通过"]}
            for step_id in ("S1", "S2", "S3")
        ],
    })
    await tools["publishPlan"].ainvoke({"plan_id": 1})
    return tools


async def _set_revision_execution_state(database, session_id):
    done = {"checks": [{"criterion": 1, "observation": "已通过"}], "artifacts": ["src/api.py"]}
    failure = {"failure_reason": "接口与计划不一致", "attempts": [{"status": "failed"}]}
    async with database.session() as db:
        await dao.set_plan_status(db, 1, "executing", session_id=session_id)
        await dao.set_plan_status(db, 1, "failed", session_id=session_id)
        first = await db.get(PlanStep, (1, "S1"))
        second = await db.get(PlanStep, (1, "S2"))
        first.status, first.evidence = "done", done
        second.status, second.evidence = "failed", failure
    return done, failure


async def test_revise_published_plan_validates_entire_patch_before_writing(plans):
    database, session_id, other_id = plans
    tools = await _published_revision_fixture(database, session_id)
    revise = tools["revisePlan"].ainvoke
    selected = {"plan_id": 1, "steps": [{"step_id": "S2", "goal": "新目标"}]}
    assert "未找到本会话可修订" in await revise(selected)
    assert "未找到本会话可修订" in await _tools(database, other_id)["revisePlan"].ainvoke(selected)
    await _set_revision_execution_state(database, session_id)
    assert "标题、全局说明和步骤数量不可变" in await revise({**selected, "title": "改标题"})
    assert "标题、全局说明和步骤数量不可变" in await revise({**selected, "remove_step_ids": ["S3"]})
    assert "只能修改现有步骤" in await revise({
        **selected, "steps": [*selected["steps"], {"step_id": "S4", "goal": "新增"}],
    })
    assert "只能修订 pending 或 failed 步骤" in await revise({
        **selected, "steps": [*selected["steps"], {"step_id": "S1", "content_md": "改已完成正文"}],
    })
    assert "步骤依赖成环" in await revise({
        **selected, "steps": [{"step_id": "S2", "depends_on": ["S3"]}],
    })
    assert "不能包含通配符" in await revise({
        **selected, "steps": [{"step_id": "S2", "write_scope": ["src/*"]}],
    })
    assert "步骤没有实际变更" in await revise({
        **selected, "steps": [{"step_id": "S2", "goal": "更新实现"}],
    })
    other_state = TurnState(confirmed_plan_id=19)
    assert "本轮已获授权的方案编号不一致" in await revise(
        selected, config={"configurable": {"turn_state": other_state}},
    )
    async with database.session() as db:
        pending = await db.get(PlanStep, (1, "S3"))
        pending.status = "running"
    assert "仍有 running 步骤" in await revise(selected)
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "failed"
        failed = await db.get(PlanStep, (1, "S2"))
        assert (failed.status, failed.goal, failed.content_md) == ("failed", "更新实现", "原正文 S2")


async def test_revision_resumes_same_plan_through_main_planner_and_coder(plans, monkeypatch):
    database, session_id, _ = plans
    tools = await _published_revision_fixture(database, session_id)
    repo = RepoSpec(owner="team", repo="project")
    session = Session(str(uuid.uuid4()), session_id, repo, repo.web_url)
    records = TurnRecords(database=database)
    await records.record_plan_once(session, await records.plan_snapshot(session))
    async with database.session() as db:
        [(original_record, _)] = await dao.list_records_with_detail(db, session_id=session_id)
        record_id = original_record.id
    done, failure = await _set_revision_execution_state(database, session_id)
    planner = _PlanningModel(replies=[
        _call("revisePlan", "revise", plan_id=1, steps=[
            {"step_id": "S2", "goal": "兼容现有接口", "content_md": "修订正文 S2",
             "done_criteria": ["兼容测试通过"]},
            {"step_id": "S3", "write_scope": ["tests/"]},
        ]),
        AIMessage(content="原方案 #1 已进入 executing，S2 和 S3 已修订。"),
    ])
    coder = _PlanningModel(replies=[
        _call("readPlanStep", "body", plan_id=1, step_id="S2"),
        _call("recordPlanStep", "start", plan_id=1, step_id="S2", status="running"),
        AIMessage(content="S2 已按新正文开始执行。"),
    ])
    main = _PlanningModel(replies=[
        _call("write_todos", "todo", todos=[{"content": "修订方案", "status": "in_progress"}]),
        _call("task", "plan", subagent_type="planner", description="修订原方案 #1"),
        _call("get_unexecuted_plan", "manifest", plan_id=1),
        _call("write_todos", "todo2", todos=[{"content": "续跑方案", "status": "in_progress"}]),
        _call("task", "code", subagent_type="coder", description="用原方案 #1 在原分支继续 S2"),
        AIMessage(content="已续跑方案 #1。"),
    ])
    profile = profile_for("coding")
    models = {"planner": planner, "coder": coder}
    graph = build_agent(
        model=main, backend=None, tools=[tools["get_unexecuted_plan"]], store=None,
        checkpointer=InMemorySaver(), system_prompt="修订后续跑",
        middleware=graph_middleware("main", main, profile=profile),
        subagents=build_subagents(
            tools_by_role={
                "planner": [tools["revisePlan"]],
                "coder": [tools["readPlanStep"], tools["recordPlanStep"]],
            },
            model_for=lambda role: models.get(role, main),
            middleware_for=lambda role, model: graph_middleware(role, model, profile=profile),
        ),
    )
    state = TurnState(confirmed_plan_id=1, work_task_payload={"task_id": 1})
    state.plan_step_attempts[(1, "S2")] = 4
    result = await graph.ainvoke({"messages": [HumanMessage("修订受阻的步骤并继续")]}, config={
        "configurable": {"thread_id": "resume-original", "turn_state": state},
    })
    manifest = next(m for m in result["messages"] if isinstance(m, ToolMessage)
                    and m.tool_call_id == "manifest")
    payload = json.loads(manifest.content)
    assert payload["status"] == "executing"
    assert payload["ready"] == ["S2"]
    assert json.loads(next(
        m.content for prompt in planner.prompts for m in prompt
        if isinstance(m, ToolMessage) and m.tool_call_id == "revise"
    )) == {
        "plan_id": 1, "status": "executing", "updated_steps": ["S2", "S3"],
        "reset_steps": ["S2"], "next_action": "resume_execution",
    }
    body = json.loads(next(
        m.content for prompt in coder.prompts for m in prompt
        if isinstance(m, ToolMessage) and m.tool_call_id == "body"
    ))
    assert body["upstream"] == {"S1": done}
    assert body["content_md"] == "修订正文 S2"
    assert body["done_criteria"] == ["兼容测试通过"]
    assert body["evidence"]["reset_history"][0]["evidence"] == failure
    assert state.plan_id == state.confirmed_plan_id == 1
    assert state.awaiting_plan_confirmation_id is None
    assert state.plan_step_attempts[(1, "S2")] == 1
    async with database.session() as db:
        plan = await dao.get_latest_plan(db, session_id=session_id)
        assert (plan.id, plan.status, plan.replaces_plan_id) == (1, "executing", None)
        assert plan.finished_at is None
        assert await dao.get_plan(db, session_id=session_id, plan_id=2) is None
        first, second, third = await dao.structured_plans.list_plan_steps(db, 1)
        assert (first.status, first.content_md, first.evidence) == ("done", "原正文 S1", done)
        assert second.status == "running"
        assert (third.status, third.write_scope) == ("pending", ["tests/"])

    async def resolve(*args, **kwargs):
        return session

    monkeypatch.setattr(session_routes, "resolve_session", resolve)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(database=database)))
    page = await session_routes.get_records(session.public_id, request)
    [card] = page.items
    assert card.id == record_id
    assert card.extra["plan_id"] == 1 and card.extra["status"] == "executing"
    assert "修订正文 S2" in card.content and "原正文 S2" not in card.content


async def test_structured_plan_workflow_on_sqlite(plans):
    database, session_id, other_id = plans
    tools = _tools(database, session_id)
    created = await tools["createPlanDraft"].ainvoke({
        "title": "支付确认", "content": "确认失败要补偿。",
        "steps": [
            {"step_id": "S1", "goal": '确定 "接口"'},
            {"step_id": "S2", "goal": "支付侧", "depends_on": ["S1"], "write_scope": ["pay/"]},
        ],
    })
    plan_id = int(re.search(r"plan_id=(\d+)", created)[1])
    selected = {"plan_id": plan_id}
    async with database.session() as db:
        assert await dao.get_latest_plan(db, session_id=session_id) is None
    assert "S1, S2" in await tools["publishPlan"].ainvoke(selected)
    assert json.loads(await tools["getPlanDraft"].ainvoke({}))["missing"] == ["S1", "S2"]
    for step_id, body in (("S1", "接口正文"), ("S2", "支付侧详细正文")):
        saved = await tools["savePlanSteps"].ainvoke({
            **selected, "steps": [{
                "step_id": step_id, "content_md": body, "done_criteria": ["对应测试通过"],
            }],
        })
        assert f"已保存 {step_id}" in saved
    assert "已发布" in await tools["publishPlan"].ainvoke(selected)
    assert "没有可继续编辑" in await tools["getPlanDraft"].ainvoke(selected)
    assert "没有未执行" in await tools["get_unexecuted_plan"].ainvoke(selected)
    assert "不允许" in await tools["updatePlanStatus"].ainvoke({**selected, "status": "executing"})
    assert "未找到本会话已确认" in await tools["readPlanStep"].ainvoke({
        **selected, "step_id": "S1",
    })
    assert "已确认方案用 revisePlan 原地修订步骤" in await tools["savePlanSteps"].ainvoke({
        **selected, "steps": [{
            "step_id": "S1", "content_md": "替换正文", "done_criteria": ["替换验收标准"],
        }],
    })

    server = TurnRecords(database=database)
    session = SimpleNamespace(db_id=session_id)
    assert await server.confirm_requested_plan(session, "可以不确认实施吗？") is None
    assert await server.confirm_requested_plan(session, "方案重置下，然后重新执行") is None
    with pytest.raises(ValueError, match="等待确认"):
        await server.confirm_requested_plan(session, f"续跑方案 #{plan_id}")
    with pytest.raises(ValueError, match="没有找到"):
        await server.confirm_requested_plan(SimpleNamespace(db_id=other_id), f"确认实施 #{plan_id}")
    assert await server.confirm_requested_plan(session, f"确认实施 #{plan_id}") == plan_id

    manifest = await tools["get_unexecuted_plan"].ainvoke(selected)
    assert json.loads(manifest)["ready"] == ["S1"]
    assert "接口正文" not in manifest
    assert "支付侧详细正文" not in manifest
    assert "已更新为 executing" in await tools["updatePlanStatus"].ainvoke({
        **selected, "status": "executing",
    })
    assert "前置步骤尚未验收" in await tools["readPlanStep"].ainvoke({**selected, "step_id": "S2"})
    assert "前置步骤尚未验收" in await tools["recordPlanStep"].ainvoke({
        **selected, "step_id": "S2", "status": "running",
    })
    assert "接口正文" in await tools["readPlanStep"].ainvoke({**selected, "step_id": "S1"})
    first = {**selected, "step_id": "S1"}
    assert json.loads(await tools["recordPlanStep"].ainvoke({
        **first, "status": "running",
    }))["status"] == "running"
    assert "每项验收" in await tools["recordPlanStep"].ainvoke({**first, "status": "done"})
    assert json.loads(await tools["recordPlanStep"].ainvoke({
        **first, "status": "done", "artifacts": ["src/interfaces/pay.py"],
        "checks": [{"criterion": 1, "observation": "接口测试通过"}],
    }))["status"] == "done"
    step = await tools["readPlanStep"].ainvoke({**selected, "step_id": "S2"})
    assert "支付侧详细正文" in step and "src/interfaces/pay.py" in step
    assert "接口正文" not in step
    assert "还有步骤未验收" in await tools["updatePlanStatus"].ainvoke({
        **selected, "status": "done",
    })
    await tools["recordPlanStep"].ainvoke({**selected, "step_id": "S2", "status": "running"})
    assert await server.confirm_requested_plan(session, f"续跑方案 #{plan_id}") == plan_id
    async with database.session() as db:
        plan = await dao.get_plan(db, session_id=session_id, plan_id=plan_id)
        assert plan.status == "executing"
        assert (await db.get(PlanStep, (plan_id, "S1"))).status == "done"
        assert (await db.get(PlanStep, (plan_id, "S2"))).status == "running"
        payload = await load_plan_payload(db, plan)
        assert "node1 --> node2" in payload["content"]
        assert "支付侧详细正文" in payload["content"]
        await dao.add_record(
            db, session_id=session_id, type="user", summary="出方案", content="出方案",
        )
        await dao.add_record(
            db, session_id=session_id, type="plan", summary=plan.title, ref_id=plan_id,
            content=payload["content"], extra={"format_version": 2, "status": plan.status},
        )
    async with database.session() as db:
        assert ("plan", f"方案 #{plan_id} 支付确认 [executing]") in await dao.recent_dialogue(
            db, session_id=session_id,
        )
    await tools["updatePlanStatus"].ainvoke({**selected, "status": "executing"})
    await tools["recordPlanStep"].ainvoke({**selected, "step_id": "S2", "status": "running"})
    await tools["recordPlanStep"].ainvoke({
        **selected, "step_id": "S2", "status": "done",
        "checks": [{"criterion": 1, "observation": "支付侧测试通过"}],
    })
    async with database.session() as db:
        resumed = await db.get(PlanStep, (plan_id, "S2"))
        assert [attempt["status"] for attempt in resumed.evidence["attempts"]] == ["done"]
    assert "已更新为 done" in await tools["updatePlanStatus"].ainvoke({
        **selected, "status": "done",
    })


@pytest.mark.parametrize("reset_only", [False, True], ids=["confirmed-retry", "reset-only"])
async def test_failed_plan_reset_preserves_evidence_and_waits_only_when_unconfirmed(plans, reset_only):
    database, session_id, _ = plans
    tools = _tools(database, session_id)
    await tools["createPlanDraft"].ainvoke({
        "title": "重试测试", "content": "验证失败步骤",
        "steps": [
            {"step_id": "S1", "goal": "已验收"},
            {"step_id": "S2", "goal": "待重试", "depends_on": ["S1"]},
        ],
    })
    done_evidence = {"checks": [{"criterion": 1, "observation": "已验收"}]}
    failed_evidence = {"failure_reason": "测试失败", "attempts": [{"attempt": 1, "status": "failed"}]}
    async with database.session() as db:
        first, second = await dao.structured_plans.list_plan_steps(db, 1)
        first.status, first.evidence = "done", done_evidence
        second.status, second.evidence = "failed", failed_evidence
        await dao.set_plan_status(db, 1, "failed", session_id=session_id)

    server = TurnRecords(database=database)
    session = SimpleNamespace(db_id=session_id)
    assert await server.confirm_requested_plan(session, "方案重置下，然后重新执行") is None
    with pytest.raises(ValueError, match="确认实施"):
        await server.confirm_requested_plan(session, "续跑方案 #1")
    assert "不允许" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "status": "executing"})
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "failed"

    if reset_only:
        result = json.loads(await tools["resetPlanStatus"].ainvoke({"plan_id": 1}))
        assert result["requires_confirmation"] is True
        assert result["status"] == "awaiting_confirmation"
        assert result["next_action"] == "confirm_implementation"
        assert "不允许" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "status": "executing"})
    assert await server.confirm_requested_plan(session, "确认实施 #1") == 1
    manifest = json.loads(await tools["get_unexecuted_plan"].ainvoke({"plan_id": 1}))
    assert manifest["status"] == "pending"
    assert manifest["ready"] == ["S2"]
    async with database.session() as db:
        first, second = await dao.structured_plans.list_plan_steps(db, 1)
        assert (first.status, first.evidence) == ("done", done_evidence)
        assert second.status == "pending"
        [reset] = second.evidence["reset_history"]
        assert reset["evidence"] == failed_evidence
    assert "已更新为 executing" in await tools["updatePlanStatus"].ainvoke({
        "plan_id": 1, "status": "executing",
    })


async def test_independent_plan_publishes_before_coding_executes(plans, tmp_path):
    from deepagents.backends.filesystem import FilesystemBackend

    database, session_id, _ = plans
    tools = _tools(database, session_id)
    repo = RepoSpec(owner="team", repo="project")
    session = Session(str(uuid.uuid4()), session_id, repo, repo.web_url)
    plan = _PlanningModel(replies=[
        _call("createPlanDraft", "draft", title="支付确认", content="核对状态",
              steps=[{"step_id": "S1", "goal": "核对状态"}]),
        _call("savePlanSteps", "steps", plan_id=1, steps=[
            {"step_id": "S1", "content_md": "读取并检查状态", "done_criteria": ["检查通过"]},
        ]),
        _call("publishPlan", "publish", plan_id=1),
        AIMessage(content="方案已发布，请确认实施 #1。"),
    ])
    coder = _PlanningModel(replies=[
        _call("recordPlanStep", "start-step", plan_id=1, step_id="S1", status="running"),
        AIMessage(content="S1 已开始"),
    ])
    main = _PlanningModel(replies=[
        _call("updatePlanStatus", "start-plan", plan_id=1, status="executing"),
        _call("write_todos", "todo", todos=[{"content": "实施 S1", "status": "in_progress"}]),
        _call("task", "code", subagent_type="coder", description="实施方案 #1 的 S1"),
        AIMessage(content="稍后继续"),
    ])
    settings = FAKE_SETTINGS.model_copy(update={
        "deployment_mode": "standalone", "context_summary_enabled": False,
        "wsl_root": str(tmp_path / "sandboxes"),
    })
    selected_roles = []

    def model_for(role):
        selected_roles.append(role)
        return {PLAN_FORM: plan, "coder": coder}.get(role, main)

    manager = SessionManager(
        settings=settings, model_for=model_for,
        fallback_for=lambda role: None, web_search_tool=build_web_search_tool(settings),
        store=None, checkpointer=InMemorySaver(), database=database,
    )
    sandbox = await WslSandboxProvider(settings).create(
        session_id=session.public_id, initialize=False,
    )
    runtime = SessionRuntime(sandbox, FilesystemBackend(root_dir=tmp_path, virtual_mode=True))
    service = HarnessService(settings=settings, manager=manager, database=database)
    frames = [event async for event in service._executor.execute(
        session, runtime, "出一份支付确认方案", "plan", (), state=TurnState(),
    )]
    assert selected_roles == [PLAN_FORM]
    assert "你是独立的方案智能体 Plan" in repr(plan.prompts)
    assert {frame["name"] for frame in frames if frame["type"] == "tool"} == {
        "createPlanDraft", "savePlanSteps", "publishPlan",
    }
    [published] = [frame["plan"] for frame in frames if frame["type"] == "plan"]
    assert published["plan_id"] == 1 and published["status"] == "awaiting_confirmation"
    usage = [frame["usage"] for frame in frames if frame["type"] == "usage"][-1]
    assert usage["tool_calls"] == 3 and usage["calls_by_role"] == {"main": (4, 3)}
    assert await service._executor._records.confirm_requested_plan(session, "确认实施 #1") == 1

    graph = manager.get_agent(runtime, session, profile_for("coding"))
    state = TurnState(confirmed_plan_id=1, work_task_payload={"task_id": 1})
    await graph.ainvoke({"messages": [HumanMessage("确认实施 #1")]}, config={
        "configurable": {"thread_id": session.public_id, "turn_state": state},
    })
    manifest = json.loads(await tools["get_unexecuted_plan"].ainvoke({"plan_id": 1}))
    assert manifest["status"] == "executing"
    assert manifest["steps"][0]["status"] == "running"


def test_additive_sqlite_upgrade_preserves_legacy_plan(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE plans (
                id INTEGER PRIMARY KEY, session_id BIGINT NOT NULL,
                owner TEXT NOT NULL, repo TEXT NOT NULL, title TEXT,
                content TEXT NOT NULL, steps JSON, status TEXT NOT NULL DEFAULT 'pending',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                started_at DATETIME, finished_at DATETIME
            );
            INSERT INTO plans (id, session_id, owner, repo, content, steps)
            VALUES (3, 1, 'team', 'project', '旧方案全文', '[{"goal":"旧步骤"}]');
        """)

    report = repair_standalone_schema(path, backup_dir=tmp_path / "backups")
    assert report.plan.healthy
    assert report.backup_path is None
    assert not (tmp_path / "backups").exists()
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT format_version, replaces_plan_id, content, steps FROM plans WHERE id = 3"
        ).fetchone() == (1, None, "旧方案全文", '[{"goal":"旧步骤"}]')
        assert db.execute("SELECT count(*) FROM plan_steps").fetchone() == (0,)


@pytest.mark.parametrize("graph", [
    {"S1": ["S1"]},
    {"S1": ["S2"]},
    {"S1": ["S2"], "S2": ["S1"]},
])
def test_invalid_dependency_graphs_are_rejected(graph):
    with pytest.raises(ValueError):
        validate_dependencies(graph)


async def test_completed_steps_are_compacted_only_in_model_requests():
    first = ToolMessage(
        content='{"plan_id":42,"step_id":"S1","content_md":"S1 原始正文"}',
        tool_call_id="read1", name="readPlanStep",
    )
    complete = ToolMessage(
        content='{"plan_id":42,"step_id":"S1","status":"done"}',
        tool_call_id="done1", name="recordPlanStep",
    )
    active = ToolMessage(
        content='{"plan_id":42,"step_id":"S2","content_md":"S2 原始正文"}',
        tool_call_id="read2", name="readPlanStep",
    )
    request = SimpleNamespace(messages=[first, complete, active], override=SimpleNamespace)

    async def handler(modified):
        return modified.messages

    result = await PlanStepContextMiddleware().awrap_model_call(request, handler)
    assert "S1 原始正文" not in result[0].content
    assert "S1 原始正文" in request.messages[0].content
    assert result[2] == active
