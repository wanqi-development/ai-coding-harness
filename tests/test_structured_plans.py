from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from pydantic import Field

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.profiles import profile_for
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.agent.turn_context import TurnContext, TurnEvents, TurnRequest
from ai_coding_harness.api.routes import sessions as session_routes
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding
from ai_coding_harness.db.dao.structured_plans import validate_dependencies
from ai_coding_harness.db.models import AgentSession, PlanStep, User
from ai_coding_harness.safety.git_approval import APPROVAL_OPTIONS
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.server.turn.common import load_plan_payload
from ai_coding_harness.session.manager import Session
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import WorkspaceManager
from ai_coding_harness.tools.plan import build_plan_tools
from tests.agent_middleware import graph_middleware
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.session_factory import single_repo_session
from tests.test_plan_events import FAKE_SETTINGS
from tests.turn_context import bound_context, tool_config, turn_context


@pytest.fixture
async def plans(tmp_path):
    database = PostgresTestDatabase(Settings(
        _env_file=None, database_url=postgres_url(),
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


def _tools(database, session_id, *, reader="planner", bindings=(), user_id=None):
    session = Session(
        public_id=str(session_id), db_id=session_id, user_id=user_id,
        repositories={b.id: b for b in bindings},
    )
    return {
        tool.name: tool
        for tool in build_plan_tools(database, session, Settings(_env_file=None), reader=reader)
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
    manager = SimpleNamespace(_db=database, _checkpointer=InMemorySaver(), settings_for=lambda _: Settings(_env_file=None))
    manager.thread_id = lambda _: "plan-session"
    return manager


async def _create_close_test_plan(database, session_id, status):
    tools = _tools(database, session_id)
    await tools["create_plan"].ainvoke({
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
    builder = StateGraph(MessagesState)
    builder.add_node("delete_plan", ToolNode([_tools(database, session_id)["deletePlan"]]))
    builder.add_edge(START, "delete_plan")
    builder.add_edge("delete_plan", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    events = TurnEvents()
    config = {"configurable": {
        "thread_id": "plan-session", "allow_stopped_plan_close": admitted, "turn_events": events,
    }}
    result = await graph.ainvoke({"messages": [_call("deletePlan", "delete-plan", plan_id=1)]}, config)
    snapshot = await graph.aget_state(config)
    if choice is None:
        assert not snapshot.interrupts
        assert json.loads(result["messages"][-1].text)["code"] == "PLAN_CLOSE_BLOCKED"
    else:
        [pending] = snapshot.interrupts
        assert pending.value["kind"] == "plan_delete"
        approval_id = pending.value["approval_id"]
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session_id, plan_id=1)
            assert plan.status == status
            if choice == "changed":
                await dao.set_plan_status(db, 1, "done", session_id=session_id)
            if choice != "forged":
                row = await interrupts.get_request(db, session_id=session_id, interrupt_id=approval_id, lock=True)
                assert interrupts.details_for(row)["plan_title"] == "可关闭的方案"
                await interrupts.dao.bind_checkpoint(
                    db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id=pending.id, continuation={},
                )
                await submit_choice(db, row, "allow" if choice == "changed" else choice)
                await interrupts.begin_resume(db, row=row, choice="allow" if choice == "changed" else choice)
        result = await graph.ainvoke(Command(resume={pending.id: {
            "approval_id": approval_id, "choice": "deny" if choice == "deny" else "allow",
        }}), config)
        assert not (await graph.aget_state(config)).interrupts
    async with database.session() as db:
        plan = await dao.get_plan(db, session_id=session_id, plan_id=1)
        step = await db.get(PlanStep, (1, "S1"))
        assert plan.status == final_status and plan.content == "实施细节"
        assert step is not None and step.goal == "保留步骤记录"
        assert await dao.plan_record_exists(db, session_id=session_id, plan_id=1) == (status != "draft")
    changes = [e["plan_id"] for e in events.drain() if e["type"] == "plan_changed"]
    assert changes == ([1] if final_status == "closed" and status != "draft" else [])
    if final_status == "closed":
        assert "已删除" in result["messages"][-1].text


@pytest.mark.parametrize("choice", ["allow", "deny", "forged", "changed_old", "changed_draft", "running"])
async def test_replacement_requires_consent_for_unchanged_plans(plans, choice):
    database, sid, _ = plans
    tools = await _published_revision_fixture(database, sid)
    async with database.session() as db:
        await dao.set_plan_status(db, 1, "executing", session_id=sid)
    await tools["create_plan"].ainvoke({
        "title": "独立重做", "content": "新方案",
        "steps": [{"step_id": "A", "goal": "重做", "content_md": "新实现", "done_criteria": ["通过"]}],
    })
    args = {"plan_id": 2, "action": "publish", "replaces_plan_id": 1}
    assert "需要用户确认" in await tools["updatePlanStatus"].ainvoke(args)
    builder = StateGraph(MessagesState)
    builder.add_node("publish", ToolNode([tools["updatePlanStatus"]]))
    builder.add_edge(START, "publish")
    builder.add_edge("publish", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    events = TurnEvents()
    config = {"configurable": {"thread_id": "replace-plan", "turn_events": events}}
    first = await graph.ainvoke({"messages": [_call("updatePlanStatus", "publish-new", **args)]}, config)
    assert first.get("__interrupt__"), first["messages"][-1].text
    [pending] = (await graph.aget_state(config)).interrupts
    approval_id = pending.value["approval_id"]
    decision = "deny" if choice == "deny" else "allow"
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=sid, plan_id=1) == "executing"
        assert await dao.plan_status(db, session_id=sid, plan_id=2) == "draft"
        row = await interrupts.get_request(db, session_id=sid, interrupt_id=approval_id, lock=True)
        payload = interrupts.public_payload(row)
        assert payload["action"] == "replacePlan" and payload["details"]["plan_id"] == 1
        assert "不会自动继承" in payload["details"]["reason"] and "#2" in payload["details"]["reason"]
        if choice != "forged":
            await interrupts.dao.bind_checkpoint(
                db, session_id=sid, interrupt_id=row.id, graph_interrupt_id=pending.id, continuation={},
            )
            await submit_choice(db, row, decision)
            await interrupts.begin_resume(db, row=row, choice=decision)
        if choice == "running":
            (await db.get(PlanStep, (1, "S1"))).status = "running"
    if choice in {"changed_old", "changed_draft"}:
        await tools["create_plan"].ainvoke({"plan_id": 1 if choice == "changed_old" else 2, "title": "已变更"})
    await graph.ainvoke(Command(resume={pending.id: {"approval_id": approval_id, "choice": decision}}), config)
    assert not (await graph.aget_state(config)).interrupts
    async with database.session() as db:
        old = await dao.get_plan(db, session_id=sid, plan_id=1)
        new = await dao.get_plan(db, session_id=sid, plan_id=2)
        row = await interrupts.get_request(db, session_id=sid, interrupt_id=approval_id)
        assert interrupts.response_consumed(row) == (choice == "allow")
        changes = events.drain()
        assert [e["plan_id"] for e in changes] == ([1, 2] if choice == "allow" else [])
        if choice == "allow":
            assert "record_id" not in changes[0] and changes[1]["record_id"]
            assert (old.status, new.status, new.replaces_plan_id) == ("superseded", "awaiting_confirmation", 1)
        else:
            assert (old.status, new.status, new.replaces_plan_id) == ("executing", "draft", None)


async def test_git_approval_for_executing_plan_only_offers_allow_and_deny(plans):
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
        request = {
            "session_id": session_id, "request_hash": "git-request", "tool_call_id": "git-tool",
            "command": "git reset --hard", "action": "reset", "risk": "discard_worktree",
            "options": APPROVAL_OPTIONS, "details": {},
            "expires_at": datetime.now(UTC) + timedelta(minutes=10),
        }
        from ai_coding_harness.core.interrupts import InterruptKind
        row = await interrupts.create_request(
            db, kind=InterruptKind.GIT_APPROVAL, thread_id=service._manager.thread_id(session), **request,
        )
        git_id = row.id
    pending_git = await service._approval_store.bind_interrupt(session, git_id, "git-interrupt", state={"plan_id": 1})
    for payload in (pending_git, await service.pending_interrupt(session)):
        assert payload["approval_id"] == git_id
        assert [option["id"] for option in payload["options"]] == ["deny", "allow"]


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
        TurnContext(session, runtime, TurnRequest(message="关闭方案 #1")), "plan", (),
        agent=graph, graph_input={"messages": [{"role": "user", "content": "关闭方案 #1"}]},
    )]
    [approval] = [event["approval"] for event in before if event["type"] == "approval"]
    assert approval["kind"] == "plan_delete"
    assert before[-1] == {"type": "done", "paused": True}
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "executing"
        row = await interrupts.get_request(db, session_id=session_id, interrupt_id=approval["approval_id"])
        assert row.continuation["intent"] == "plan"
        await submit_choice(db, row, "allow")

    after = [event async for event in service.resume_interrupt(session, approval["approval_id"], "allow")]
    assert [e["plan_id"] for e in after if e["type"] == "plan_changed"] == [1]
    usage = [event["usage"] for event in after if event["type"] == "usage"][-1]
    assert usage["model"] == "plan-model"
    assert usage["tool_calls"] == 1 and usage["calls_by_role"] == {"main": (2, 1)}
    assert await service.pending_interrupt(session) is None
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "closed"


async def test_planner_returns_summary_and_preserves_prior_tool_history(plans, caplog, logical_turn_id):
    database, session_id, _ = plans
    tools = _tools(database, session_id)
    draft = "SENTINEL_DRAFT_CONTENT"
    detail = "SENTINEL_STEP_DETAIL"
    receipt = "方案 9 状态已更新为 executing。"
    child_reply = "方案 #1 已发布，待确认。核对支付状态后再实施。"
    planner = _PlanningModel(replies=[
        _call("create_plan", "draft", title="支付改造", content=draft,
              steps=[{"step_id": "S1", "goal": "核对状态"}]),
        _call("create_plan", "details", plan_id=1,
              steps=[{"step_id": "S1", "content_md": detail, "done_criteria": ["达标"]}]),
        _call("updatePlanStatus", "publish", plan_id=1, action="publish"),
        AIMessage(content=child_reply),
    ])
    main = _PlanningModel(replies=[
        _call("write_todos", "todo", todos=[{"id": "t1", "content": "拟定方案", "status": "in_progress"}]),
        _call("task", "plan", subagent_type="planner", parent_todo_id="t1", description="制定支付改造方案"),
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
                    "create_plan", "create_plan", "updatePlanStatus",
                )
            ]},
            model_for=lambda _role: planner,
            middleware_for=lambda role, model: graph_middleware(role, model, profile=profile),
        ),
    )
    context = turn_context()
    config = {"configurable": {
        "thread_id": "plan-session",
        "log_outer_turn_calls": True,
    }}
    old = _call("updatePlanStatus", "prior", plan_id=9, status="executing")
    with caplog.at_level(logging.INFO, logger="ai_coding_harness.agent.middleware.logging"):
        result = await graph.ainvoke({"messages": [
            HumanMessage("旧方案"), old,
            ToolMessage(receipt, name="updatePlanStatus", tool_call_id="prior"),
            HumanMessage("只出新方案"),
        ]}, config=config, context=context)
    assert context.accounting.calls_by_role == {"main": (3, 2), "planner": (4, 3)}
    [summary] = [record.message for record in caplog.records if "本轮调用汇总" in record.message]
    assert "模型 7 次 · 工具 5 次" in summary
    await graph.ainvoke({"messages": [HumanMessage("继续讨论")]}, config=config, context=turn_context())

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
    assert detail in await tools["get_plan"].ainvoke({"plan_id": 1, "key": "steps", "step_id": "S1"})
    assert detail not in await tools["getPlanReference"].ainvoke({"plan_id": 1})


async def test_revise_draft_preserves_saved_content_and_rejects_invalid_edits(plans):
    database, session_id, other_id = plans
    tools = _tools(database, session_id)
    created = await tools["create_plan"].ainvoke({
        "title": "原始草稿", "content": "原约束", "parallel_execution": True,
        "steps": [
            {"step_id": "S1", "goal": "接口"},
            {"step_id": "S2", "goal": "实现", "depends_on": ["S1"], "write_scope": ["src/"]},
            {"step_id": "S3", "goal": "补充"},
        ],
    })
    plan_id = json.loads(created)["plan_id"]
    selected = {"plan_id": plan_id}
    await tools["create_plan"].ainvoke({
        **selected, "steps": [{"step_id": "S2", "content_md": "已保存正文", "done_criteria": ["验证"]}],
    })
    assert "仅可保存本会话" in await _tools(database, other_id)["create_plan"].ainvoke(selected)
    assert "引用了不存在的步骤" in await tools["create_plan"].ainvoke({
        **selected, "title": "这次无效", "remove_step_ids": ["S1"],
    })
    assert "不能包含通配符" in await tools["create_plan"].ainvoke({
        **selected, "steps": [{"step_id": "S2", "write_scope": ["src/*"]}],
    })
    draft = json.loads(await tools["get_plan"].ainvoke(dict(selected, key="steps")))
    assert draft["title"] == "原始草稿"
    assert [step["step_id"] for step in draft["steps"]] == ["S1", "S2", "S3"]

    result = json.loads(await tools["create_plan"].ainvoke({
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
    draft = json.loads(await tools["get_plan"].ainvoke(dict(selected, key="steps")))
    content = json.loads(await tools["get_plan"].ainvoke({**selected, "key": "content"}))
    assert (content["title"], content["content"]) == ("更新标题", "新约束")
    assert [step["step_id"] for step in draft["steps"]] == ["S1", "S2", "S4"]
    assert draft["steps"][1] == {
        "step_id": "S2", "goal": "新目标", "depends_on": [], "write_scope": [], "status": "pending",
        "session_repo_id": None, "read_scope": [], "attempt_count": 0, "schedule_state": "ready",
    }
    async with database.session() as db:
        step = await db.get(PlanStep, (plan_id, "S2"))
        assert (step.content_md, step.done_criteria) == ("已保存正文", ["验证"])


async def _published_revision_fixture(database, session_id, *, binding_id=None, user_id=None):
    tools = _tools(database, session_id, user_id=user_id)
    await tools["create_plan"].ainvoke({
        "title": "原方案", "content": "保留约束", "parallel_execution": True,
        "steps": [
            {**step, "session_repo_id": binding_id} if binding_id else step for step in (
                {"step_id": "S1", "goal": "接口", "write_scope": ["src/api.py"]},
                {"step_id": "S2", "goal": "更新实现", "depends_on": ["S1"]},
                {"step_id": "S3", "goal": "后续", "depends_on": ["S2"]},
            )
        ],
    })
    await tools["create_plan"].ainvoke({
        "plan_id": 1, "steps": [
            {"step_id": step_id, "content_md": f"原正文 {step_id}", "done_criteria": ["测试通过"]}
            for step_id in ("S1", "S2", "S3")
        ],
    })
    await tools["updatePlanStatus"].ainvoke(dict({"plan_id": 1}, action="publish"))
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
    revise = tools["create_plan"].ainvoke
    selected = {"plan_id": 1, "steps": [{"step_id": "S2", "goal": "新目标"}]}
    assert json.loads(await revise(selected))["status"] == "awaiting_confirmation"
    assert "仅可保存本会话" in await _tools(database, other_id)["create_plan"].ainvoke(selected)
    await _set_revision_execution_state(database, session_id)
    assert "只能修改已有" in await revise({**selected, "remove_step_ids": ["S3"]})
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
    assert "方案没有实际变更" in await revise({
        **selected, "steps": [{"step_id": "S2", "goal": "新目标"}],
    })
    other = turn_context()
    other.plan.bind(19)
    assert "本轮已获授权的方案编号不一致" in await revise(
        selected, config=tool_config(other),
    )
    async with database.session() as db:
        pending = await db.get(PlanStep, (1, "S3"))
        pending.status = "running"
    assert "仍有 running 步骤" in await revise(selected)
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "failed"
        failed = await db.get(PlanStep, (1, "S2"))
        assert (failed.status, failed.goal, failed.content_md) == ("failed", "新目标", "原正文 S2")


@pytest.mark.parametrize("status", ["executing", "pending", "failed"])
async def test_revision_only_resets_changed_failure_and_keeps_original_progress(plans, status):
    database, sid, _ = plans
    tools = await _published_revision_fixture(database, sid)
    done, _ = await _set_revision_execution_state(database, sid)
    attempts = {"attempts": [{"status": "failed"}] * 3, "failure_reason": "验收条件与实际接口冲突"}
    unrelated = {"attempts": [{"status": "failed"}], "requires_replan": True}
    async with database.session() as db:
        await dao.set_plan_status(db, 1, status, session_id=sid)
        (await db.get(PlanStep, (1, "S2"))).evidence = attempts
        other = await db.get(PlanStep, (1, "S3"))
        other.status, other.evidence = "failed", unrelated
        started = (await dao.get_plan(db, session_id=sid, plan_id=1)).started_at
    if status == "executing":
        manifest = json.loads(await tools["get_plan"].ainvoke({"plan_id": 1, "key": "steps"}))
        assert manifest["retryable"] == ["S2"]
    result = json.loads(await tools["create_plan"].ainvoke({
        "plan_id": 1, "content": "保留原任务", "steps": [{"step_id": "S2", "done_criteria": ["实际接口通过"]}],
    }))
    assert result["plan_id"] == 1 and result["reset_steps"] == ["S2"]
    assert result["status"] == ("awaiting_confirmation" if status == "pending" else status)
    async with database.session() as db:
        plan = await dao.get_latest_plan(db, session_id=sid)
        assert plan.id == 1 and plan.replaces_plan_id is None
        if status == "executing":
            assert plan.started_at == started
        first, second, third = await dao.structured_plans.list_plan_steps(db, 1)
        assert (first.status, first.evidence) == ("done", done)
        assert second.status == "pending" and second.done_criteria == ["实际接口通过"]
        assert second.evidence["reset_history"][0]["evidence"] == attempts
        assert (third.status, third.evidence) == ("failed", unrelated)
    if status == "executing":
        claim = json.loads(await tools["recordPlanStep"].ainvoke({"plan_id": 1, "step_id": "S2", "status": "running"}))
        assert claim["status"] == "running"
        assert "仍有 running 步骤" in await tools["create_plan"].ainvoke({"plan_id": 1, "title": "并发修订"})
        async with database.session() as db:
            assert (await dao.get_latest_plan(db, session_id=sid)).title != "并发修订"


@pytest.mark.parametrize("status", ["done", "closed", "superseded"])
async def test_revision_refuses_terminal_plan(plans, status):
    database, sid, _ = plans
    tools = await _published_revision_fixture(database, sid)
    async with database.session() as db:
        await dao.set_plan_status(db, 1, status, session_id=sid)
    assert "仅可保存本会话" in await tools["create_plan"].ainvoke({"plan_id": 1, "content": "改写"})


async def test_revision_resumes_same_plan_through_main_planner_and_coder(plans, monkeypatch, logical_turn_id):
    database, session_id, _ = plans
    from ai_coding_harness.db.dao.session_repositories import list_bindings

    async with database.session() as db:
        db.add(User(id=2, username="author"))
        await db.flush()
        (await db.get(AgentSession, session_id)).user_id = 2
        await add_binding(db, session_id=session_id, platform="gitee", owner="team", name="project",
                          url="https://gitee.com/team/project")
        binding, = await list_bindings(db, session_id)
    tools = await _published_revision_fixture(database, session_id, binding_id=binding.id, user_id=2)
    repo = RepoSpec(owner="team", repo="project")
    session = single_repo_session(str(uuid.uuid4()), session_id, repo)
    async with database.session() as db:
        [(original_record, _)] = await dao.list_records_with_detail(db, session_id=session_id)
        record_id = original_record.id
    done, _ = await _set_revision_execution_state(database, session_id)
    session.user_id = 2
    session.repositories = {binding.id: binding}
    async with database.session() as db:
        task = await dao.create_work_task(
            db, session=session, plan_id=1, session_repo_id=binding.id, title="修订", requirement_summary="修订",
        )
    planner = _PlanningModel(replies=[
        _call("create_plan", "revise", plan_id=1, steps=[
            {"step_id": "S2", "goal": "兼容现有接口", "content_md": "修订正文 S2",
             "done_criteria": ["兼容测试通过"]},
            {"step_id": "S3", "write_scope": ["tests/"]},
        ]),
        AIMessage(content="原方案 #1 仍为 failed，S2 和 S3 已修订。"),
    ])
    coder = _PlanningModel(replies=[
        _call("get_plan", "body", plan_id=1, step_id="S2", key="steps"),
        _call("recordPlanStep", "start", plan_id=1, step_id="S2", status="running"),
        AIMessage(content="S2 已按新正文开始执行。"),
    ])
    main = _PlanningModel(replies=[
        _call("write_todos", "todo", todos=[{"id": "t1", "content": "修订方案", "status": "in_progress"}]),
        _call("task", "plan", subagent_type="planner", parent_todo_id="t1", description="修订原方案 #1"),
        _call("get_plan", "manifest", plan_id=1, key="content"),
        AIMessage(content="方案已修订，等待用户授权重试。"),
        _call("updatePlanStatus", "retry-plan", plan_id=1, action="retry"),
        _call("updatePlanStatus", "start-plan", plan_id=1, action="start"),
        _call("write_todos", "todo2", todos=[{"id": "t2", "content": "续跑方案", "status": "in_progress"}]),
        _call("task", "code", subagent_type="coder", parent_todo_id="t2", description="用原方案 #1 在原分支继续 S2"),
        AIMessage(content="已续跑方案 #1。"),
    ])
    profile = profile_for("coding")
    models = {"planner": planner, "coder": coder}
    graph = build_agent(
        model=main, backend=None, store=None,
        tools=[_tools(database, session_id, reader="coding", user_id=2)[name] for name in ("get_plan", "updatePlanStatus")],
        checkpointer=InMemorySaver(), system_prompt="修订后续跑",
        middleware=graph_middleware("main", main, profile=profile),
        subagents=build_subagents(
            tools_by_role={
                "planner": [tools["create_plan"]],
                "coder": [_tools(database, session_id, reader="coder")["get_plan"], tools["recordPlanStep"]],
            },
            model_for=lambda role: models.get(role, main),
            middleware_for=lambda role, model: graph_middleware(role, model, profile=profile),
        ),
    )
    from ai_coding_harness.session.task_context import TaskContext

    context = bound_context(TaskContext(session_id, binding.id, "/repo", task_id=1, plan_id=1, operation="resume"))
    context.plan.bind(1)
    context.plan.record_attempt(1, "S2", 4)
    result = await graph.ainvoke({"messages": [HumanMessage("修订受阻的步骤并继续")]}, config={
        "configurable": {"thread_id": "resume-original"},
    }, context=context)
    manifest = next(m for m in result["messages"] if isinstance(m, ToolMessage)
                    and m.tool_call_id == "manifest")
    payload = json.loads(manifest.content)
    assert payload["status"] == "failed" and "steps" not in payload
    assert json.loads(next(
        m.content for prompt in planner.prompts for m in prompt
        if isinstance(m, ToolMessage) and m.tool_call_id == "revise"
    )) == {
        "plan_id": 1, "status": "failed", "updated_steps": ["S2", "S3"],
        "reset_steps": ["S2"], "removed_steps": [], "missing": [],
    }
    from ai_coding_harness.server.turn.work_task_service import open_task

    context = bound_context(TaskContext(session_id, binding.id, "/repo", task_id=task.id, plan_id=1, operation="resume"))
    context.session = session
    context.base_workspace = session, context.base_workspace[1]
    await open_task(None, database, session, {"plan_id": 1}, context)
    context.plan.bind(1)
    resumed = await graph.ainvoke({"messages": [HumanMessage("授权重试修订后的方案 #1")]}, config={
        "configurable": {"thread_id": "resume-original"},
    }, context=context)
    receipts = {m.tool_call_id: m.content for m in resumed["messages"] if isinstance(m, ToolMessage)}
    assert "已更新为 pending" in receipts["retry-plan"]
    assert "已更新为 executing" in receipts["start-plan"]
    body = json.loads(next(
        m.content for prompt in coder.prompts for m in prompt
        if isinstance(m, ToolMessage) and m.tool_call_id == "body"
    ))
    assert body["upstream"] == {"S1": done}
    assert body["content_md"] == "修订正文 S2"
    assert body["done_criteria"] == ["兼容测试通过"]
    assert "reset_history" not in body["evidence"]
    assert context.plan.plan_id == context.plan.confirmed_plan_id == 1
    assert context.plan.awaiting_confirmation_id is None
    assert context.plan.attempt_count(1, "S2") == 1, receipts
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


async def test_structured_plan_workflow_on_postgres(plans):
    database, session_id, other_id = plans
    tools = _tools(database, session_id)
    created = await tools["create_plan"].ainvoke({
        "title": "支付确认", "content": "确认失败要补偿。",
        "steps": [
            {"step_id": "S1", "goal": '确定 "接口"'},
            {"step_id": "S2", "goal": "支付侧", "depends_on": ["S1"], "write_scope": ["pay/"]},
        ],
    })
    plan_id = json.loads(created)["plan_id"]
    selected = {"plan_id": plan_id}
    async with database.session() as db:
        assert await dao.get_latest_plan(db, session_id=session_id) is None
    assert "S1, S2" in await tools["updatePlanStatus"].ainvoke(dict(selected, action="publish"))
    assert json.loads(await tools["get_plan"].ainvoke({"key": "steps"}))["missing"] == ["S1", "S2"]
    for step_id, body in (("S1", "接口正文"), ("S2", "支付侧详细正文")):
        saved = await tools["create_plan"].ainvoke({
            **selected, "steps": [{
                "step_id": step_id, "content_md": body, "done_criteria": ["对应测试通过"],
            }],
        })
        assert json.loads(saved)["updated_steps"] == [step_id]
    assert "已发布" in await tools["updatePlanStatus"].ainvoke(dict(selected, action="publish"))
    assert json.loads(await tools["get_plan"].ainvoke(dict(selected, key="steps")))["status"] == "awaiting_confirmation"
    assert "TURN_REQUIRED" in await tools["updatePlanStatus"].ainvoke({**selected, "action": "start"})
    assert "未找到本会话已确认" in await _tools(database, session_id, reader="coder")["get_plan"].ainvoke(selected)
    assert "未找到本会话已确认" in await _tools(database, session_id, reader="coder")["get_plan"].ainvoke(dict({
        **selected, "step_id": "S1",
    }, key="steps"))
    revised = json.loads(await tools["create_plan"].ainvoke({
        **selected, "steps": [{
            "step_id": "S1", "content_md": "修订后的接口正文", "done_criteria": ["替换验收标准"],
        }],
    }))
    assert revised["status"] == "awaiting_confirmation"
    assert "TURN_REQUIRED" in await tools["updatePlanStatus"].ainvoke({**selected, "action": "start"})

    # This fixture intentionally has no user or repository. Exercise the step API
    # from a seeded execution. Authenticated transitions are in test_plan_lifecycle.
    async with database.session() as db:
        assert await dao.get_plan(db, session_id=other_id, plan_id=plan_id) is None
        await dao.set_plan_status(db, plan_id, "executing", session_id=session_id)

    manifest = await tools["get_plan"].ainvoke(dict(selected, key="steps"))
    assert json.loads(manifest)["ready"] == ["S1"]
    assert "接口正文" not in manifest
    assert "支付侧详细正文" not in manifest
    assert "前置步骤尚未验收" in await _tools(database, session_id, reader="coder")["get_plan"].ainvoke(dict({**selected, "step_id": "S2"}, key="steps"))
    assert "前置步骤尚未验收" in await tools["recordPlanStep"].ainvoke({
        **selected, "step_id": "S2", "status": "running",
    })
    assert "接口正文" in await tools["get_plan"].ainvoke(dict({**selected, "step_id": "S1"}, key="steps"))
    first = {**selected, "step_id": "S1"}
    claim = json.loads(await tools["recordPlanStep"].ainvoke({**first, "status": "running"}))
    first["execution_token"] = claim["execution_token"]
    assert claim["status"] == "running"
    assert "每项验收" in await tools["recordPlanStep"].ainvoke({**first, "status": "done"})
    assert json.loads(await tools["recordPlanStep"].ainvoke({
        **first, "status": "done", "artifacts": ["src/interfaces/pay.py"],
        "checks": [{"criterion": 1, "observation": "接口测试通过"}],
    }))["status"] == "done"
    step = await tools["get_plan"].ainvoke(dict({**selected, "step_id": "S2"}, key="steps"))
    assert "支付侧详细正文" in step and "src/interfaces/pay.py" in step
    assert "接口正文" not in step
    assert "还有步骤未验收" in await tools["updatePlanStatus"].ainvoke({
        **selected, "action": "complete",
    })
    await tools["recordPlanStep"].ainvoke({**selected, "step_id": "S2", "status": "running"})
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
    detail = json.loads(await _tools(database, session_id, reader="coder")["get_plan"].ainvoke({
        **selected, "step_id": "S2", "key": "steps",
    }))
    await tools["recordPlanStep"].ainvoke({
        **selected, "step_id": "S2", "status": "done", "execution_token": detail["execution_token"],
        "checks": [{"criterion": 1, "observation": "支付侧测试通过"}],
    })
    async with database.session() as db:
        resumed = await db.get(PlanStep, (plan_id, "S2"))
        assert [attempt["status"] for attempt in resumed.evidence["attempts"]] == ["done"]
    assert "已更新为 done" in await tools["updatePlanStatus"].ainvoke({
        **selected, "action": "complete",
    })


async def test_failed_plan_repair_preserves_evidence_and_requires_a_change(plans):
    database, session_id, _ = plans
    tools = _tools(database, session_id)
    await tools["create_plan"].ainvoke({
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

    assert "TURN_REQUIRED" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "action": "start"})
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "failed"

    assert "没有实际变更" in await tools["create_plan"].ainvoke({"plan_id": 1})
    result = json.loads(await tools["create_plan"].ainvoke({
        "plan_id": 1, "content": "修改全局正文后重试",
    }))
    assert result["status"] == "failed" and result["reset_steps"] == ["S2"]
    manifest = json.loads(await tools["get_plan"].ainvoke(dict({"plan_id": 1}, key="steps")))
    assert manifest["status"] == "failed"
    assert manifest["ready"] == ["S2"]
    async with database.session() as db:
        first, second = await dao.structured_plans.list_plan_steps(db, 1)
        assert (first.status, first.evidence) == ("done", done_evidence)
        assert second.status == "pending"
        [reset] = second.evidence["reset_history"]
        assert reset["evidence"] == failed_evidence
    assert "TURN_REQUIRED" in await tools["updatePlanStatus"].ainvoke({
        "plan_id": 1, "action": "retry",
    })


@pytest.mark.parametrize("graph", [
    {"S1": ["S1"]},
    {"S1": ["S2"]},
    {"S1": ["S2"], "S2": ["S1"]},
])
def test_invalid_dependency_graphs_are_rejected(graph):
    with pytest.raises(ValueError):
        validate_dependencies(graph)


async def test_plan_conflict_counts_same_and_cross_session_without_details(plans):
    from ai_coding_harness.db.dao.plan_conflicts import count_overlapping_plans
    from ai_coding_harness.db.dao.session_repositories import list_bindings
    from ai_coding_harness.db.models import Plan

    database, session_id, other_id = plans
    async with database.session() as db:
        for sid, owner in ((session_id, "team"), (other_id, "TEAM")):
            await add_binding(
                db, session_id=sid, platform="gitee", owner=owner, name="project",
                url="https://gitee.com/team/project",
            )

        [own_repo] = await list_bindings(db, session_id)
        [other_repo] = await list_bindings(db, other_id)

    def outline(binding):
        return {
            "title": "private plan",
            "content": "private details",
            "steps": [{"step_id": "a", "goal": "change", "depends_on": [],
                       "write_scope": ["src/api"], "session_repo_id": binding.id}],
        }

    other_tools = _tools(database, other_id)
    own_tools = _tools(database, session_id)
    await other_tools["create_plan"].ainvoke(outline(other_repo))
    await own_tools["create_plan"].ainvoke(outline(own_repo))
    response = await own_tools["create_plan"].ainvoke(outline(own_repo))
    assert "2 个其他活动方案" in response
    assert "private" not in response
    plan_id = json.loads(response)["plan_id"]

    async with database.session() as db:
        assert await count_overlapping_plans(
            db, session_id=session_id, plan_id=plan_id, paths=["src/api/routes.py"],
        ) == 2
        assert await count_overlapping_plans(
            db, session_id=session_id, plan_id=plan_id, paths=["src/api_old/routes.py"],
        ) == 0
        plan = await db.get(Plan, plan_id)
        plan.status = "pending"

    payload = json.loads(await own_tools["get_plan"].ainvoke(dict({"plan_id": plan_id, "step_id": "a"}, key="steps")))
    assert "2 个其他活动方案" in payload["conflict_warning"]


@pytest.mark.parametrize("previous_status", ["awaiting_confirmation", "executing"])
async def test_publish_independent_plan_preserves_previous_and_requires_explicit_selection(
    plans, previous_status,
):
    database, session_id, _ = plans
    tools = await _published_revision_fixture(database, session_id)
    async with database.session() as db:
        await dao.set_plan_status(db, 1, previous_status, session_id=session_id)

    await tools["create_plan"].ainvoke({
        "title": "独立需求", "content": "不替代旧方案",
        "steps": [{"step_id": "B1", "goal": "修改独立模块"}],
    })
    await tools["create_plan"].ainvoke({
        "plan_id": 2, "steps": [{
            "step_id": "B1", "content_md": "独立模块变更", "done_criteria": ["测试通过"],
        }],
    })
    assert "方案 #2 已发布" in await tools["updatePlanStatus"].ainvoke(dict({"plan_id": 2}, action="publish"))
    async with database.session() as db:
        previous = await dao.get_plan(db, session_id=session_id, plan_id=1)
        current = await dao.get_plan(db, session_id=session_id, plan_id=2)
        assert previous.status == previous_status
        assert current.status == "awaiting_confirmation"
        assert current.replaces_plan_id is None

    for pid in (1, 2):
        ref = json.loads(await tools["getPlanReference"].ainvoke({"plan_id": pid}))
        assert ref["plan_id"] == pid


async def test_step_repository_scope_uses_canonical_identity(plans):
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings

    database, session_id, other_id = plans
    async with database.session() as db:
        for sid, name in ((session_id, "backend"), (other_id, "frontend")):
            await add_binding(
                db, session_id=sid, platform="gitee", owner="team", name=name,
                url=f"https://gitee.com/team/{name}",
            )
        await add_binding(
            db, session_id=session_id, platform="gitee", owner="TEAM", name="frontend",
            url="https://gitee.com/TEAM/frontend",
        )
        primary, frontend = await list_bindings(db, session_id)
        other_primary, = await list_bindings(db, other_id)

    tools = _tools(database, session_id, bindings=(primary, frontend))
    listed = json.loads(await tools["listPlanRepositories"].ainvoke({}))["repositories"]
    assert [item["session_repo_id"] for item in listed] == [primary.id, frontend.id]
    others = _tools(database, other_id)
    outline = {"title": "feature", "content": "scope"}
    step = {"step_id": "S1", "goal": "change", "write_scope": ["src/api"]}
    other_step = {**step, "session_repo_id": other_primary.id}
    assert json.loads(await others["create_plan"].ainvoke({**outline, "steps": [other_step]}))["status"] == "draft"
    assert "必须指定" in await tools["create_plan"].ainvoke({**outline, "steps": [step]})
    assert "不属于本会话" in await tools["create_plan"].ainvoke({
        **outline, "steps": [{**step, "session_repo_id": other_primary.id}],
    })
    unrelated = await tools["create_plan"].ainvoke({
        **outline, "steps": [{**step, "session_repo_id": primary.id}],
    })
    assert "可能重叠" not in unrelated
    related = await tools["create_plan"].ainvoke({
        **outline, "steps": [{**step, "session_repo_id": frontend.id}],
    })
    assert "1 个其他活动方案" in related
    plan_id = json.loads(related)["plan_id"]
    manifest = json.loads(await tools["get_plan"].ainvoke(dict({"plan_id": plan_id}, key="steps")))
    assert manifest["steps"][0]["session_repo_id"] == frontend.id
    async with database.session() as db:
        await dao.set_plan_status(db, plan_id, "executing", session_id=session_id)
    assert "工作区不匹配" in await tools["recordPlanStep"].ainvoke({
        "plan_id": plan_id, "step_id": "S1", "status": "running",
    })
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=plan_id) == "executing"


async def test_revision_moves_repository_without_changing_plan_identity(plans):
    from ai_coding_harness.db.dao.plan_repositories import list_plan_repository_ids
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings

    database, session_id, _ = plans
    async with database.session() as db:
        for name in ("backend", "frontend"):
            await add_binding(
                db, session_id=session_id, platform="github", owner="team", name=name,
                url=f"https://github.com/team/{name}",
            )
        backend, frontend = await list_bindings(db, session_id)

    async def targets(plan_id):
        async with database.session() as db:
            return await list_plan_repository_ids(db, session_id=session_id, plan_id=plan_id)

    session = Session(
        public_id="s", db_id=session_id,
        repositories={b.id: b for b in (backend, frontend)},
    )
    settings = Settings(_env_file=None, plan_step_max_failures=2)
    tools = {tool.name: tool for tool in build_plan_tools(database, session, settings)}
    created = json.loads(await tools["create_plan"].ainvoke({
        "title": "move", "content": "scope",
        "steps": [{"step_id": "API", "goal": "fix", "session_repo_id": backend.id}],
    }))
    plan_id = created["plan_id"]
    assert await targets(plan_id) == (backend.id,)
    async with database.session() as db:
        await dao.set_plan_status(db, plan_id, "failed", session_id=session_id)
    revised = json.loads(await tools["create_plan"].ainvoke({
        "plan_id": plan_id, "steps": [{"step_id": "API", "session_repo_id": frontend.id}],
    }))
    assert (revised["plan_id"], revised["status"]) == (plan_id, "failed")
    assert await targets(plan_id) == (frontend.id,)
    manifest = json.loads(await tools["get_plan"].ainvoke({"plan_id": plan_id, "key": "steps"}))
    assert manifest["steps"][0]["session_repo_id"] == frontend.id
    assert manifest["max_step_retries"] == 1
    from ai_coding_harness.db.models import PlanCheckout

    async with database.session() as db:
        db.add(PlanCheckout(plan_id=plan_id, session_repo_id=frontend.id, base_ref="main", base_commit="a" * 40))
        await dao.set_plan_status(db, plan_id, "executing", session_id=session_id)
    assert "已有工作区" in await tools["create_plan"].ainvoke({
        "plan_id": plan_id, "steps": [{"step_id": "API", "session_repo_id": backend.id}],
    })
    assert await targets(plan_id) == (frontend.id,)


async def test_prepare_plan_execution_reuses_sandbox_and_pins_repository_and_base(plans):
    from unittest.mock import AsyncMock

    from ai_coding_harness.db.dao.session_repositories import list_bindings
    from ai_coding_harness.db.models import PlanCheckout

    database, session_id, _ = plans
    async with database.session() as db:
        from ai_coding_harness.db.models import User

        db.add(User(id=1, username="owner"))
        await db.flush()
        (await db.get(AgentSession, session_id)).user_id = 1
        await add_binding(
            db, session_id=session_id, platform="gitee", owner="team", name="project",
            url="https://gitee.com/team/project",
        )
        binding, = await list_bindings(db, session_id)
    tools = _tools(database, session_id)
    for _ in range(2):
        await tools["create_plan"].ainvoke({
            "title": "feature", "content": "scope",
            "steps": [{"step_id": "S1", "goal": "change", "session_repo_id": binding.id}],
        })

    session = Session(
        public_id="session", db_id=session_id, user_id=1, repositories={binding.id: binding},
    )
    sha = "a" * 40
    sandbox = SimpleNamespace(run=AsyncMock(side_effect=[
        SimpleNamespace(exit_code=0, stdout=f"main\n{sha}"),
        SimpleNamespace(exit_code=0),
        SimpleNamespace(exit_code=0, stdout=f"main\n{'b' * 40}"),
        SimpleNamespace(exit_code=0),
        SimpleNamespace(exit_code=0, stdout=f"main\n{'b' * 40}"),
    ]))
    workspaces = WorkspaceManager(settings=Settings(_env_file=None), database=database, store=None, safety=None)
    shared = SandboxRuntime(sandbox=sandbox, backend=object())
    # A missing plan binding cannot be inferred from the only repository in the session.
    empty = json.loads(await tools["create_plan"].ainvoke({"title": "empty", "content": "draft"}))
    with pytest.raises(ValueError, match="方案目标仓库"):
        await workspaces.prepare_plan(session, shared, empty["plan_id"])
    sandbox.run.assert_not_awaited()
    with pytest.raises(ValueError, match="openWorkTask"):
        await workspaces.prepare_plan(session, shared, 1)
    sandbox.run.assert_not_awaited()
    async with database.session() as db:
        assert await dao.get_task_by_plan(db, session=session, plan_id=1) is None
        for pid in (1, 2):
            await dao.create_work_task(db, session=session, session_repo_id=binding.id, plan_id=pid,
                                       title="feature", requirement_summary="scope")
    _, first = await workspaces.prepare_plan(session, shared, 1)
    _, second = await workspaces.prepare_plan(session, shared, 2)
    assert first.sandbox is second.sandbox is shared.sandbox
    assert not hasattr(shared, "repo_dir")
    assert first.backend is not second.backend and first.backend is not shared.backend
    assert first.task.repo_dir.endswith(f"/tasks/{first.task.task_id}/{binding.repository_id}")
    assert second.task.repo_dir.endswith(f"/tasks/{second.task.task_id}/{binding.repository_id}")
    assert first.task.branch != second.task.branch and first.task.base_ref == second.task.base_ref == "main"
    assert first.task.session_repo_id == second.task.session_repo_id == binding.id
    async with database.session() as db:
        assert (await db.get(PlanCheckout, (1, binding.id))).base_commit == sha
        assert (await db.get(PlanCheckout, (2, binding.id))).base_commit == "b" * 40
    fetch = sandbox.run.await_args_list[0].args[0]
    assert 'fetch --no-write-fetch-head -- origin "+refs/heads/$base:$target"' in fetch
    assert 'target="refs/remotes/origin/$base"' in fetch
    assert "base=" + "b" * 40 in sandbox.run.await_args_list[3].args[0]
    _, resumed = await workspaces.prepare_plan(session, shared, 1, expected_binding=binding.id)
    assert resumed.task.branch == first.task.branch
    assert sandbox.run.await_count == 5
    command = sandbox.run.await_args.args[0]
    assert "fetch" not in command and sha in command
    async with database.session() as db:
        assert (await db.get(PlanCheckout, (1, binding.id))).base_commit == sha


@pytest.mark.parametrize("multi", [False, True])
async def test_repository_delivery_requires_verified_steps_before_pr(plans, monkeypatch, multi):
    from unittest.mock import AsyncMock

    from ai_coding_harness.db.dao.plan_repositories import list_plan_repository_ids
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
    from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage
    from ai_coding_harness.tools import git
    from ai_coding_harness.tools.work_task import WorkTaskContext

    database, session_id, _ = plans
    async with database.session() as db:
        db.add(User(id=1, username="owner"))
        await db.flush()
        (await db.get(AgentSession, session_id)).user_id = 1
        await add_binding(
            db, session_id=session_id, platform="gitee", owner="team", name="backend",
            url="https://gitee.com/team/backend",
        )
        await add_binding(
            db, session_id=session_id, platform="gitee", owner="team", name="frontend",
            url="https://gitee.com/team/frontend",
        )
        backend, frontend = await list_bindings(db, session_id)
    tools = _tools(database, session_id, bindings=(backend, frontend), user_id=1)
    draft = await tools["create_plan"].ainvoke({
        "title": "前后端变更", "content": "后端契约先交付",
        "steps": [
            *([{"step_id": "UI", "goal": "界面", "session_repo_id": frontend.id, "depends_on": ["API"]}]
              if multi else []),
            {"step_id": "API", "goal": "接口", "session_repo_id": backend.id, "depends_on": ["Schema"]},
            {"step_id": "Schema", "goal": "契约", "session_repo_id": backend.id},
        ],
    })
    assert json.loads(draft)["plan_id"] == 1

    def unexpected_recalculation(_steps):
        pytest.fail("delivery reads must use the persisted repository order")

    monkeypatch.setattr(
        "ai_coding_harness.db.dao.plan_repositories.repository_order", unexpected_recalculation,
    )
    async with database.session() as db:
        expected = (backend.id, frontend.id) if multi else (backend.id,)
        assert await list_plan_repository_ids(db, session_id=session_id, plan_id=1) == expected
        (await db.get(PlanStep, (1, "Schema"))).status = "done"
        await dao.set_plan_status(db, 1, "executing", session_id=session_id)

    sha = "a" * 40
    session = Session(
        public_id="session", db_id=session_id, user_id=1, repositories={b.id: b for b in (backend, frontend)},
    )
    sandbox = SimpleNamespace(run=AsyncMock(side_effect=[
        SimpleNamespace(exit_code=0, stdout=f"main\n{sha}"),
        SimpleNamespace(exit_code=0),
        SimpleNamespace(exit_code=0, stdout=f"main\n{sha}"),
        SimpleNamespace(exit_code=0),
    ]))
    workspaces = WorkspaceManager(settings=Settings(_env_file=None), database=database, store=None, safety=None)
    runtime = SandboxRuntime(sandbox=sandbox, backend=object())
    async with database.session() as db:
        await dao.create_work_task(db, session=session, session_repo_id=backend.id, plan_id=1,
                                   title="delivery", requirement_summary="change")
    first_session, first_runtime = await workspaces.prepare_plan(session, runtime, 1)
    assert (first_session.repo.repo, first_runtime.task.session_repo_id) == ("backend", backend.id)

    snapshots = {}

    async def deliver(binding, repo_name, step_id):
        from ai_coding_harness.agent.coder_target import CoderTarget
        from ai_coding_harness.session.task_context import TaskContext
        branch = f"harness/task-{first_runtime.task.task_id}-repo-{binding.repository_id}"
        async with database.session() as db:
            task = await dao.get_task_by_plan(db, session=session, plan_id=1)
            await dao.append_task_submission(
                db, session=session, session_repo_id=binding.id, plan_id=1, task_id=task.id, commit_sha=sha, head_sha=sha,
                branch=branch, base_ref="main", summary="change",
                changed_files=["src/change.py"], verification=["tests passed"],
            )
        repo = RepoSpec(owner="team", repo=repo_name)
        remote = {
            "number": 7, "state": "open", "html_url": f"{repo.web_url}/pulls/7",
            "head": {"ref": branch, "sha": sha}, "base": {"ref": "main"}, "title": "change",
        }
        snapshots[repo_name] = remote
        client = SimpleNamespace(
            get_pull=AsyncMock(side_effect=lambda **kw: snapshots[kw["repo"]]),
            find_open_pull=AsyncMock(return_value=None), create_pr=AsyncMock(return_value=remote),
        )
        monkeypatch.setattr(git, "build_git_client", lambda *_: client)
        monkeypatch.setattr(git, "reconcile_git", AsyncMock())
        pr = next(tool for tool in git.build_pr_tools(
            Settings(_env_file=None), repo, database=database, session_id=session_id,
            work_task_ctx=WorkTaskContext(database, session),
        ) if tool.name == "create_pr")
        bound = TaskContext(
            session_id, binding.id, "/worktree", task_id=task.id, plan_id=1, branch=branch, base_ref="main",
        )
        args = {"task_id": task.id, "title": "change", "body": "tests passed"}
        context = turn_context(task=bound, session=session.for_repository(binding.id))
        context.plan.bind(1)
        config = tool_config(context)
        target = CoderTarget(1, replace(bound, operation="execute"), "sandbox", 0, 0)
        await target.verify(database, context.session)
        assert "仍有步骤未验收" in await pr.ainvoke(args, config=config)
        client.create_pr.assert_not_awaited()
        async with database.session() as db:
            step = await db.get(PlanStep, (1, step_id))
            step.status = "done"
            stages = await list_repository_stages(db, session_id=session_id, plan_id=1)
            assert next_repository_stage(stages).binding == binding
        assert "PR 已创建" in await pr.ainvoke(args, config=config)
        client.create_pr.assert_awaited_once()
        with pytest.raises(ValueError, match="关联 PR"):
            await target.verify(database, context.session)
        delivered = replace(target, task=replace(target.task, pull_request_id=context.task.pull_request_id))
        with pytest.raises(ValueError, match="仓库阶段"):
            await delivered.verify(database, context.session)

    await deliver(backend, "backend", "API")
    first = json.loads(await tools["getPlanDelivery"].ainvoke({"plan_id": 1}))
    assert first["repositories"][0]["pr"]["number"] == 7
    if not multi:
        assert first["next_session_repo_id"] is None
        assert "已更新为 done" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "action": "complete"})
        return
    assert first["next_session_repo_id"] == frontend.id
    assert "还有步骤未验收" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "action": "complete"})
    async with database.session() as db:
        (await db.get(PlanStep, (1, "UI"))).status = "failed"
    blocked = json.loads(await tools["getPlanDelivery"].ainvoke({"plan_id": 1}))
    assert [repo["status"] for repo in blocked["repositories"]] == ["delivered", "blocked"]
    assert blocked["next_session_repo_id"] == frontend.id
    resumed_session, resumed_runtime = await workspaces.prepare_plan(session, runtime, 1)
    assert (resumed_session.repo.repo, resumed_runtime.task.session_repo_id) == ("frontend", frontend.id)
    assert resumed_runtime.sandbox is first_runtime.sandbox

    await deliver(frontend, "frontend", "UI")
    final = json.loads(await tools["getPlanDelivery"].ainvoke({"plan_id": 1}))
    assert final["next_session_repo_id"] is None
    assert [repo["status"] for repo in final["repositories"]] == ["delivered", "delivered"]
    assert len({repo["pr"]["url"] for repo in final["repositories"]}) == 2
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "executing"
    assert "已更新为 done" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "action": "complete"})
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=1) == "done"


async def test_record_step_failure_and_retry_control_plan_status_in_parallel_batch(plans):
    database, session_id, _ = plans
    tools = _tools(database, session_id)
    payload = await tools["create_plan"].ainvoke({
        "title": "并行验证", "content": "验证步骤状态和方案状态联动", "parallel_execution": True,
        "steps": [
            {"step_id": key, "goal": key, "content_md": "检查", "done_criteria": ["通过"]}
            for key in ("A", "B", "C")
        ],
    })
    plan_id = json.loads(payload)["plan_id"]
    async with database.session() as db:
        await dao.set_plan_status(db, plan_id, "executing", session_id=session_id)

    async def step(step_id, status, **extra):
        return await tools["recordPlanStep"].ainvoke({
            "plan_id": plan_id, "step_id": step_id, "status": status, **extra,
        })

    checks = [{"criterion": 1, "observation": "已验收"}]
    old = None
    for attempt in range(3):
        claim = json.loads(await step("A", "running"))
        assert "冲突" in await step("B", "running")
        if attempt:
            assert "失效" in await step("A", "done", execution_token=old, checks=checks)
        old = claim["execution_token"]
        result = json.loads(await step("A", "failed", execution_token=old, failure_reason="测试失败"))
        assert result["plan_status"] == "executing"
        assert result["retry_available"] == (attempt < 2)
    assert json.loads(await step("A", "running"))["code"] == "STEP_BLOCKED"
    from ai_coding_harness.server.output_run_context import current_logical_run

    token = current_logical_run.set("next-user-message")
    try:
        manifest = json.loads(await tools["get_plan"].ainvoke({"plan_id": plan_id, "key": "steps"}))
        assert "A" in manifest["retryable"]
    finally:
        current_logical_run.reset(token)
    for key in ("B", "C"):
        claim = json.loads(await step(key, "running"))
        done = json.loads(await step(key, "done", execution_token=claim["execution_token"], checks=checks))
        assert done["plan_status"] == ("failed" if key == "C" else "executing")
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=session_id, plan_id=plan_id) == "failed"
        retry = await db.get(PlanStep, (plan_id, "A"))
        assert [item["status"] for item in retry.evidence["attempts"]] == ["failed"] * 3
        assert (await db.get(PlanStep, (plan_id, "B"))).status == "done"


async def test_atomic_claim_and_summary(plans):
    import asyncio

    database, session_id, _ = plans
    tools = _tools(database, session_id)
    draft = json.loads(await tools["create_plan"].ainvoke({
        "title": "调度", "summary": "目标与约束", "content": "全局正文", "parallel_execution": True,
        "steps": [
            {"step_id": k, "goal": k, "content_md": "私有步骤", "done_criteria": ["通过"], "write_scope": [k]}
            for k in ("A", "B")
        ],
    }))
    pid = draft["plan_id"]
    async with database.session() as db:
        await dao.set_plan_status(db, pid, "executing", session_id=session_id)
    args = {"plan_id": pid, "step_id": "A", "status": "running"}
    first, second = await asyncio.gather(*(tools["recordPlanStep"].ainvoke(args) for _ in range(2)))
    assert sum("execution_token" in value for value in (first, second)) == 1
    assert "已被领取" in first + second
    assert "并发上限" in await tools["recordPlanStep"].ainvoke({**args, "step_id": "B"})
    main = _tools(database, session_id, reader="coding")
    summary = json.loads(await main["get_plan"].ainvoke({"plan_id": pid}))
    assert summary["summary"] == "目标与约束"
    assert summary["progress"] == {"total": 2, "pending": 1, "running": 1, "failed": 0, "done": 0}
    assert not {"steps", "content"} & summary.keys()
    directory = await tools["get_plan"].ainvoke({"plan_id": pid, "key": "steps"})
    assert "全局正文" not in directory and "私有步骤" not in directory
    assert json.loads(directory)["ready"] == []


@pytest.mark.parametrize("status", ["done", "failed"])
async def test_step_result_receipt_can_retry_without_reexecuting_or_overwriting(plans, status):
    database, sid, _ = plans
    tools = _tools(database, sid)
    plan = json.loads(await tools["create_plan"].ainvoke({
        "title": "receipt", "content": "scope",
        "steps": [{"step_id": "A", "goal": "change", "done_criteria": ["verified"]}],
    }))
    pid = plan["plan_id"]
    async with database.session() as db:
        await dao.set_plan_status(db, pid, "executing", session_id=sid)
    record = tools["recordPlanStep"]
    args = {"plan_id": pid, "step_id": "A"}
    token = json.loads(await record.ainvoke({**args, "status": "running"}))["execution_token"]
    receipt = {**args, "status": status, "execution_token": token,
               "checks": [{"criterion": 1, "observation": "verified"}] if status == "done" else [],
               "artifacts": ["file.py"], "commit_sha": "b" * 40 if status == "done" else None,
               "failure_reason": "temporary issue" if status == "failed" else None}
    first = json.loads(await record.ainvoke(receipt))
    retry = json.loads(await record.ainvoke(receipt))
    assert retry["idempotent"] and retry["status"] == first["status"]
    assert "不能覆盖" in await record.ainvoke({**receipt, "execution_token": "old-token"})
    assert "不能覆盖" in await record.ainvoke({**receipt, "artifacts": ["other.py"]})
    async with database.session() as db:
        step = await db.get(PlanStep, (pid, "A"))
        assert len(step.evidence["attempts"]) == 1
        assert step.evidence["attempts"][0]["commit_sha"] == receipt["commit_sha"]
    if status == "failed":
        fresh = json.loads(await record.ainvoke({**args, "status": "running"}))["execution_token"]
        assert fresh != token
        assert "失效" in await record.ainvoke(receipt)


@pytest.mark.parametrize("claim_kind", ["current", "legacy_token", "legacy_no_token"])
async def test_coder_resumes_the_same_attempt_after_interruption(plans, claim_kind):
    import asyncio

    from ai_coding_harness.db.dao.session_repositories import list_bindings
    from ai_coding_harness.server.output_run_context import current_logical_run
    from ai_coding_harness.session.task_context import TaskContext

    database, sid, _ = plans
    async with database.session() as db:
        for name in ("api", "ui"):
            await add_binding(db, session_id=sid, platform="gitee", owner="team", name=name,
                              url=f"https://gitee.com/team/{name}")
        api, ui = await list_bindings(db, sid)

    tools = _tools(database, sid, reader="coder")
    draft = json.loads(await _tools(database, sid)["create_plan"].ainvoke({
        "title": "恢复步骤", "content": "实施方案",
        "steps": [{"step_id": "A", "goal": "实现接口", "session_repo_id": api.id,
                   "done_criteria": ["验收通过"]}],
    }))
    pid = draft["plan_id"]
    async with database.session() as db:
        await dao.set_plan_status(db, pid, "executing", session_id=sid)

    task = TaskContext(sid, api.id, "/api", plan_id=pid, task_id=16, operation="execute")
    args = {"plan_id": pid, "step_id": "A"}
    record, get_plan = tools["recordPlanStep"], tools["get_plan"]
    original = tool_config(turn_context(task=task))
    run = current_logical_run.set("original-run")
    try:
        assert "只有已领取" in await record.ainvoke({**args, "status": "resume"}, config=original)
        claim = json.loads(await record.ainvoke({**args, "status": "running"}, config=original))
        assert "已被领取" in await record.ainvoke({**args, "status": "running"}, config=original)
    finally:
        current_logical_run.reset(run)
    old_token = claim["execution_token"]

    if claim_kind != "current":
        async with database.session() as db:
            step = await db.get(PlanStep, (pid, "A"))
            step.evidence = {"attempts": step.evidence["attempts"]}
            if claim_kind == "legacy_no_token":
                step.execution_token = None
    else:
        for changes in ({"task_id": 17}, {"session_repo_id": ui.id}, {"operation": "deliver"}):
            other = tool_config(turn_context(task=replace(task, **changes)))
            rejected = await record.ainvoke({**args, "status": "resume", "execution_token": old_token}, config=other)
            assert "execution_token" not in rejected and old_token not in rejected
            unavailable = await get_plan.ainvoke({**args, "key": "steps"}, config=other)
            assert "resume_action" not in unavailable and old_token not in unavailable

    resumed = turn_context(task=replace(task, operation="resume"))
    resumed.plan.bind(pid)
    config = tool_config(resumed)
    detail = json.loads(await get_plan.ainvoke({**args, "key": "steps"}, config=config))
    assert detail["resume_action"] == "resume"
    assert detail.get("execution_token") == (None if claim_kind == "legacy_no_token" else old_token)
    run = current_logical_run.set("continuation-run")
    try:
        assert "失效" in await record.ainvoke({
            **args, "status": "resume", "execution_token": "stale-token",
        }, config=config)
        if claim_kind == "legacy_no_token":
            recovered = json.loads(await record.ainvoke({**args, "status": "resume"}, config=config))
            assert recovered["execution_token"] != old_token
        else:
            responses = await asyncio.gather(*(
                record.ainvoke({**args, "status": "running"}, config=config) for _ in range(2)
            ))
            assert sum("execution_token" in response for response in responses) == 1
            assert any("已被领取" in response for response in responses)
            recovered = json.loads(next(response for response in responses if "execution_token" in response))
            assert recovered["execution_token"] == old_token

        assert recovered["resumed"] is True and recovered["attempts_used"] == 0
        assert resumed.plan.attempt_count(pid, "A") == 1
        token = recovered["execution_token"]
        repeat = json.loads(await record.ainvoke({**args, "status": "resume"}, config=config))
        assert repeat == recovered
        result = json.loads(await record.ainvoke({
            **args, "status": "done", "execution_token": token,
            "checks": [{"criterion": 1, "observation": "通过"}],
        }, config=config))
        assert result["status"] == "done"
    finally:
        current_logical_run.reset(run)

    async with database.session() as db:
        step = await db.get(PlanStep, (pid, "A"))
        assert step.execution_token is None and "claim" not in step.evidence
        assert [(row["attempt"], row["status"]) for row in step.evidence["attempts"]] == [(1, "done")]


async def test_coder_revisions_are_versioned_and_preserve_delivery_order(plans):
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
    from ai_coding_harness.session.task_context import TaskContext

    database, sid, _ = plans
    async with database.session() as db:
        for name in ("api", "ui"):
            await add_binding(db, session_id=sid, platform="gitee", owner="team", name=name,
                              url=f"https://gitee.com/team/{name}")
        api, ui = await list_bindings(db, sid)
    tools = _tools(database, sid)
    draft = json.loads(await tools["create_plan"].ainvoke({
        "title": "API", "content": "约束",
        "steps": [
            {"step_id": "A", "goal": "A", "session_repo_id": api.id},
            {"step_id": "B", "goal": "B", "session_repo_id": api.id, "depends_on": ["A"]},
            {"step_id": "UI", "goal": "UI", "session_repo_id": ui.id},
        ],
    }))
    pid = draft["plan_id"]
    async with database.session() as db:
        await dao.set_plan_status(db, pid, "executing", session_id=sid)
    coder = _tools(database, sid, reader="coder")
    context = turn_context(task=TaskContext(sid, api.id, "/api", plan_id=pid))
    context.plan.bind(pid)
    cfg = tool_config(context)
    manifest = {"plan_id": pid, "key": "steps"}
    index = json.loads(await coder["get_plan"].ainvoke(manifest, config=cfg))
    assert index["ready"] == ["A"]
    patch = {"plan_id": pid, "step_id": "A", "expected_version": index["version"], "reason": "核对接口"}
    adjust = coder["update_step_definition"]
    assert "当前绑定" in await adjust.ainvoke({**patch, "write_scope": ["api"]})
    assert "成环" in await adjust.ainvoke({**patch, "depends_on": ["B"]}, config=cfg)
    assert "交付顺序" in await adjust.ainvoke({**patch, "depends_on": ["UI"]}, config=cfg)
    assert "无效" in await adjust.ainvoke({**patch, "read_scope": ["../bad"]}, config=cfg)
    assert "当前仓库" in await adjust.ainvoke({**patch, "step_id": "UI", "write_scope": ["ui"]}, config=cfg)
    change = json.loads(await adjust.ainvoke({**patch, "write_scope": ["api"], "read_scope": ["schema"]}, config=cfg))
    assert change["version"] != index["version"]
    new_index = json.loads(await coder["get_plan"].ainvoke(manifest, config=cfg))
    assert new_index["version"] == change["version"]
    assert "版本" in await adjust.ainvoke({**patch, "write_scope": ["other"]}, config=cfg)
    async with database.session() as db:
        step = await db.get(PlanStep, (pid, "A"))
        assert (step.depends_on, step.write_scope, step.read_scope) == ([], ["api"], ["schema"])
        assert step.evidence["revisions"][0]["reason"] == "核对接口"


async def test_replan_after_dependency_edit_and_bound_operation_guards(plans):
    from ai_coding_harness.db.dao.session_repositories import list_bindings
    from ai_coding_harness.session.task_context import TaskContext

    database, sid, _ = plans
    async with database.session() as db:
        await add_binding(db, session_id=sid, platform="gitee", owner="team", name="api",
                          url="https://gitee.com/team/api")
        binding, = await list_bindings(db, sid)
    tools = _tools(database, sid)
    coder = _tools(database, sid, reader="coder")
    for title in ("first", "other"):
        await tools["create_plan"].ainvoke({
            "title": title, "content": "design", "summary": "old summary",
            "steps": [{"step_id": key, "goal": key, "session_repo_id": binding.id,
                       "content_md": "detail", "done_criteria": ["tested"]} for key in ("A", "B")],
        })
    async with database.session() as db:
        for pid in (1, 2):
            await dao.set_plan_status(db, pid, "executing", session_id=sid)

    def config(operation):
        ctx = turn_context(task=TaskContext(sid, binding.id, "/api", plan_id=1, operation=operation),
                           session=SimpleNamespace(db_id=sid, user_id=None))
        ctx.plan.bind(1, delivery_only=ctx.task.delivery_only)
        return tool_config(ctx)

    run = config("execute")
    verify = config("verify")
    assert "其他工作区" in await tools["updatePlanStatus"].ainvoke({"plan_id": 2, "action": "fail"}, config=run)
    assert "仅验证" in await tools["updatePlanStatus"].ainvoke({"plan_id": 1, "action": "fail"}, config=verify)
    record = coder["recordPlanStep"]
    args = {"plan_id": 1, "step_id": "A", "status": "running"}
    token = json.loads(await record.ainvoke(args, config=run))["execution_token"]
    detail = {"plan_id": 1, "step_id": "A", "key": "steps"}
    assert token in await coder["get_plan"].ainvoke(detail, config=run)
    assert token not in await coder["get_plan"].ainvoke(detail, config=verify)
    assert token not in await coder["get_plan"].ainvoke(detail)
    failed = json.loads(await record.ainvoke({
        **args, "status": "failed", "execution_token": token, "failure_reason": "接口已废弃", "requires_replan": True,
    }, config=run))
    assert failed["plan_status"] == "executing" and not failed["retry_available"]
    assert json.loads(await record.ainvoke(args, config=run))["code"] == "STEP_BLOCKED"
    manifest = json.loads(await coder["get_plan"].ainvoke({"key": "steps"}, config=run))
    assert manifest["ready"] == ["B"] and not manifest["retryable"]
    changed = json.loads(await coder["update_step_definition"].ainvoke({
        "plan_id": 1, "step_id": "B", "expected_version": manifest["version"],
        "reason": "B 必须使用 A 的接口", "depends_on": ["A"],
    }, config=run))
    assert changed["plan_status"] == "failed"
    repair = json.loads(await tools["create_plan"].ainvoke({"plan_id": 1, "content": "替换过时接口"}, config=run))
    assert repair["reset_steps"] == ["A"]
    async with database.session() as db:
        assert (await db.get(PlanStep, (1, "A"))).evidence["reset_history"][0]["evidence"]["requires_replan"]
        assert (await dao.get_plan(db, session_id=sid, plan_id=1)).summary is None
        assert await dao.plan_status(db, session_id=sid, plan_id=2) == "executing"


async def test_notifications_follow_committed_visible_changes_only(plans, monkeypatch):
    database, sid, _ = plans
    tools = _tools(database, sid)
    events = TurnEvents()
    config = {"configurable": {"turn_events": events}}
    payload = {"title": "支付", "content": "约束", "steps": [
        {"step_id": "S1", "goal": "接口", "content_md": "实现", "done_criteria": ["通过"]},
    ]}
    await tools["create_plan"].ainvoke(payload, config=config)
    assert not events.drain()
    publish = {"plan_id": 1, "action": "publish"}
    with monkeypatch.context() as patch:
        async def reject(*args, **kwargs):
            raise RuntimeError("rollback")
        patch.setattr(dao, "add_record", reject)
        with pytest.raises(RuntimeError, match="rollback"):
            await tools["updatePlanStatus"].ainvoke(publish, config=config)
    assert not events.drain()
    async with database.session() as db:
        assert await dao.plan_status(db, session_id=sid, plan_id=1) == "draft"
    await tools["updatePlanStatus"].ainvoke(publish, config=config)
    [event] = events.drain()
    assert event["type"] == "plan_changed" and event["plan_id"] == 1 and event["record_id"]
    await tools["updatePlanStatus"].ainvoke(publish, config=config)
    await tools["get_plan"].ainvoke({"plan_id": 1, "key": "steps"}, config=config)
    assert not events.drain()
    await tools["create_plan"].ainvoke({"plan_id": 1, "content": "新约束"}, config=config)
    [update] = events.drain()
    assert update["plan_id"] == 1 and "record_id" not in update and update["change_id"] != event["change_id"]
    await tools["create_plan"].ainvoke({"plan_id": 1, "content": "新约束"}, config=config)
    assert not events.drain()
    async with database.session() as db:
        [(row, _)] = await dao.list_records_with_detail(db, session_id=sid)
        assert row.id == event["record_id"]
        plan = await dao.get_plan(db, session_id=sid, plan_id=1)
        plan.status = "closed"

    async def resolve(*args, **kwargs):
        return SimpleNamespace(db_id=sid)

    monkeypatch.setattr(session_routes, "resolve_session", resolve)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(database=database)))
    [card] = (await session_routes.get_records("session", request)).items
    assert card.id == event["record_id"] and card.content is None
    assert card.extra == {"plan_id": 1, "status": "closed", "steps": []}
