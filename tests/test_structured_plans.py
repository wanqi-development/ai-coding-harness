from __future__ import annotations

import json
import re
import sqlite3
import uuid
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.middleware.plan_step_context import PlanStepContextMiddleware
from ai_coding_harness.agent.middleware.planning import PlanningMiddleware
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao.structured_plans import validate_dependencies
from ai_coding_harness.db.models import AgentSession, PlanStep
from ai_coding_harness.db.standalone_schema import repair_standalone_schema
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.turn.common import load_plan_payload
from ai_coding_harness.server.turn.records import TurnRecordsMixin
from ai_coding_harness.tools.plan import PlanContext, build_plan_tools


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


async def test_planner_publishes_without_leaking_drafts_into_shared_context(plans):
    database, session_id, _ = plans
    context = PlanContext(session_id, "team", "project")
    tools = _tools(database, session_id)
    draft = "SENTINEL_DRAFT_CONTENT"
    detail = "SENTINEL_STEP_DETAIL"
    legacy = "SENTINEL_LEGACY_TOOL_CONTENT"
    child_reply = "SENTINEL_PLANNER_FREE_TEXT"
    planner = _PlanningModel(replies=[
        _call("createPlanDraft", "draft", title="支付改造", content=draft,
              steps=[{"step_id": "S1", "goal": "核对状态"}]),
        _call("savePlanSteps", "details", plan_id=1,
              steps=[{"step_id": "S1", "content_md": detail, "done_criteria": ["达标"]}]),
        _call("publishPlan", "publish", plan_id=1),
        _call("reportPlanning", "report", summary="核对支付状态后再实施"),
        AIMessage(content=child_reply),
    ])
    main = _PlanningModel(replies=[
        _call("write_todos", "todo", todos=[{"content": "拟定方案", "status": "in_progress"}]),
        _call("task", "blocked-coder", subagent_type="coder", description="尝试实施"),
        _call("write_todos", "todo-again", todos=[{"content": "拟定方案", "status": "in_progress"}]),
        _call("task", "plan", subagent_type="planner", description="制定支付改造方案"),
        AIMessage(content="方案已发布，请确认实施 #1。"),
        AIMessage(content="继续讨论方案。"),
    ])
    policy = policy_for("planning")
    graph = build_agent(
        model=main, backend=None, tools=[], store=None, checkpointer=InMemorySaver(),
        system_prompt="只规划",
        policy=policy,
        subagents=build_subagents(
            tools_by_role={"planner": [
                tools[name] for name in (
                    "createPlanDraft", "savePlanSteps", "publishPlan", "reportPlanning",
                )
            ]},
            model_for=lambda _role: planner,
            policies={"planner": policy},
        ),
        planning=PlanningMiddleware(database, context),
    )
    config = {"configurable": {
        "thread_id": "plan-session",
        "turn_state": TurnState(work_task_payload={"task_id": 1}),
    }}
    old = _call("storePlan", "legacy", content=legacy)
    result = await graph.ainvoke({"messages": [
        HumanMessage("旧方案"), old,
        ToolMessage(legacy, name="storePlan", tool_call_id="legacy"),
        HumanMessage("只出新方案"),
    ]}, config=config)
    await graph.ainvoke({"messages": [HumanMessage("继续讨论")]}, config=config)

    transitions = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    blocked = next(message for message in transitions if message.tool_call_id == "blocked-coder")
    assert "does not exist" in blocked.content
    brief = next(message for message in transitions if message.tool_call_id == "plan")
    assert json.loads(brief.content) == {
        "plan_id": 1, "title": "支付改造", "status": "awaiting_confirmation",
        "summary": "核对支付状态后再实施", "questions": [], "findings": [],
    }
    assert draft in repr(planner.prompts) and detail in repr(planner.prompts)
    assert all(sentinel not in repr(main.prompts) for sentinel in (draft, detail, child_reply, legacy))
    assert detail in await tools["getPlan"].ainvoke({"plan_id": 1})
    assert detail not in await tools["getPlanReference"].ainvoke({"plan_id": 1})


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
    assert "已发布的方案需另出版本" in await tools["savePlanSteps"].ainvoke({
        **selected, "steps": [{
            "step_id": "S1", "content_md": "替换正文", "done_criteria": ["替换验收标准"],
        }],
    })

    server = TurnRecordsMixin()
    server._db = database
    session = SimpleNamespace(db_id=session_id)
    assert await server._confirm_requested_plan(session, "可以不确认实施吗？") is None
    with pytest.raises(ValueError, match="没有找到"):
        await server._confirm_requested_plan(SimpleNamespace(db_id=other_id), f"确认实施 #{plan_id}")
    assert await server._confirm_requested_plan(session, f"确认实施 #{plan_id}") == plan_id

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
    async with database.session() as db:
        assert await dao.reclaim_executing_plan(
            db, session_id=session_id, plan_id=plan_id, has_pr=True,
        ) == plan_id
        plan = await dao.get_plan(db, session_id=session_id, plan_id=plan_id)
        assert plan.status == "pending"
        assert (await db.get(PlanStep, (plan_id, "S1"))).status == "done"
        assert (await db.get(PlanStep, (plan_id, "S2"))).status == "pending"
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
        assert ("plan", f"方案 #{plan_id} 支付确认 [pending]") in await dao.recent_dialogue(
            db, session_id=session_id,
        )
    await tools["updatePlanStatus"].ainvoke({**selected, "status": "executing"})
    await tools["recordPlanStep"].ainvoke({**selected, "step_id": "S2", "status": "running"})
    await tools["recordPlanStep"].ainvoke({
        **selected, "step_id": "S2", "status": "done",
        "checks": [{"criterion": 1, "observation": "支付侧测试通过"}],
    })
    assert "已更新为 done" in await tools["updatePlanStatus"].ainvoke({
        **selected, "status": "done",
    })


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
            "SELECT format_version, content, steps FROM plans WHERE id = 3"
        ).fetchone() == (1, "旧方案全文", '[{"goal":"旧步骤"}]')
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
