"""Regressions for model-selected plan delivery and explicit PR continuation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from ai_coding_harness.agent.profiles import QA_FORM
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import Plan, PlanCheckout, PlanRepository, PlanStep, WorkTask
from ai_coding_harness.server.intent import SOURCE_LLM, IntentDecision
from ai_coding_harness.server.turn.chat import ChatTurn
from ai_coding_harness.server.turn.intent import TurnContext
from ai_coding_harness.server.turn.records import TurnRecords
from ai_coding_harness.server.turn.runner import TurnExecutor
from ai_coding_harness.server.turn.usage import TurnUsage
from ai_coding_harness.session.manager import Session, SessionManager, SessionRuntime
from ai_coding_harness.tools.handoff import HandoffContext, build_handoff_tools
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.sqlite_database import SQLiteTestDatabase


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delivery", "qa_handoff"), [(True, False), (False, False), (True, True)],
    ids=["short-reply-plan-79", "new-session-pr-39", "qa-handoff-plan-79"],
)
async def test_target_is_bound_inside_executor_ignoring_old_task_9(tmp_path, monkeypatch, delivery, qa_handoff):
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
                    url="https://gitee.com/team/frontend",
                )
                binding = (await list_bindings(db, source.id))[1]
                db.add(Plan(id=79, session_id=source.id, owner="team", repo="frontend",
                            content="frontend", format_version=2, status="failed"))
                await db.flush()
                db.add(PlanStep(
                    plan_id=79, step_id="UI", position=1, goal="UI", status="done",
                    depends_on=[], write_scope=[], done_criteria=[], session_repo_id=binding.id,
                ))
                db.add(PlanRepository(plan_id=79, session_repo_id=binding.id, position=1))
                db.add(PlanCheckout(
                    plan_id=79, session_repo_id=binding.id, base_ref="master", base_commit=sha,
                ))
                scope = dao.WorkTaskScope(1, "gitee", "team", "frontend", plan_id=79, session_id=source.id)
                task = await dao.create_work_task(
                    db, scope=scope, title="frontend", requirement_summary="existing",
                    base_ref="master", branch=f"harness/plan-79-repo-{binding.id}",
                )
                expected_task_id = task.id
            else:
                binding, = await list_bindings(db, source.id)
                db.add(WorkTask(
                    id=10, user_id=1, session_id=source.id, git_platform="gitee", owner="team",
                    repo="backend", requirement_summary="different task in the current session", status="active",
                ))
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
        previous = "方案 #79 已完成，A：继续验收，B：先暂停。" if delivery else "PR #39 待续接"
        message = "选 A" if delivery else "继续处理 39 号 PR 上的合并冲突"
        intents = SimpleNamespace(
            load_context=AsyncMock(return_value=TurnContext(
                dialogue=[{"role": "assistant", "content": previous}],
            )),
            detect=AsyncMock(return_value=(
                IntentDecision("qa", "clarify", "结合对话确认", needs_clarification=True)
                if qa_handoff else IntentDecision("coding", SOURCE_LLM, "coding")
            )),
            choose_task_target=AsyncMock(side_effect=AssertionError("extra model call")),
        )
        saver = InMemorySaver()
        assemblies = []

        def get_agent(runtime, scoped_session, profile):
            assemblies.append((runtime, scoped_session))
            if qa_handoff and profile.form == QA_FORM:
                handoff_tools = build_handoff_tools(HandoffContext(manager, runtime, scoped_session, settings, QA_FORM))

                def choose_handoff(state, config: RunnableConfig):
                    assert config["configurable"]["turn_state"].work_task_id is None
                    return {"messages": [AIMessage(content="", tool_calls=[{
                        "id": "target-form", "name": "handoffTask",
                        "args": {"target_intent": "coding", "reason": "用户选择验收方案 #79"},
                    }])]}

                def report_handoff(state):
                    assert "已交给「coding」形态完成" in state["messages"][-1].content
                    assert "bound" in state["messages"][-1].content
                    return {"messages": [AIMessage(content="bound")]}

                return (
                    StateGraph(MessagesState).add_node("select", choose_handoff)
                    .add_node("tools", ToolNode(handoff_tools)).add_node("report", report_handoff)
                    .add_edge(START, "select").add_edge("select", "tools").add_edge("tools", "report")
                    .compile(checkpointer=saver)
                )
            scope = dao.WorkTaskScope(
                1, scoped_session.repo.platform.value, scoped_session.repo.owner, scoped_session.repo.repo,
                plan_id=runtime.plan_id, session_id=scoped_session.db_id, pull_request_id=runtime.pull_request_id,
            )
            tools = build_work_task_tools(WorkTaskContext(database, scope, bind_worktree=True))

            def select_tool(state, config: RunnableConfig):
                assert config["configurable"]["turn_state"].work_task_id is None
                assert config["configurable"]["turn_state"].work_task_payload is None
                assert message in state["messages"][-1].content
                assert previous == config["configurable"]["turn_state"].intent_context.dialogue[-1]["content"]
                args = {"requirement_summary": "continue", "relation": "same", "session_repo_id": binding.id}
                args.update({"plan_id": 79, "operation": "verify"} if delivery else {"pr_number": 39})
                return {"messages": [AIMessage(content="", tool_calls=[{
                    "id": "chosen-target", "name": "openWorkTask", "args": args,
                }])]}

            def report(state, config: RunnableConfig):
                turn = config["configurable"]["turn_state"]
                assert turn.work_task_id not in (None, 9)
                assert turn.validation_backend is runtime.backend
                assert turn.work_task_payload["branch"] == runtime.branch
                assert turn.work_task_payload["base_ref"] == runtime.base_ref
                if delivery:
                    assert scoped_session.repo.repo == "frontend"
                    assert runtime.repo_dir.endswith(f"/plans/plan-79/repo-{binding.id}")
                    assert turn.work_task_id == expected_task_id
                else:
                    assert turn.work_task_id != 10
                    assert runtime.repo_dir.endswith(f"/pulls/repo-{binding.id}/pr-39")
                    assert turn.execution_pr_number == 39
                    assert turn.work_task_payload["session_id"] == child.id
                assert '"task_id"' in state["messages"][-1].content
                assert runtime.repo_dir in state["messages"][-1].content
                return {"messages": [AIMessage(content="bound")]}

            return (
                StateGraph(MessagesState).add_node("select", select_tool)
                .add_node("tools", ToolNode(tools)).add_node("report", report)
                .add_edge(START, "select").add_edge("select", "tools").add_edge("tools", "report")
                .compile(checkpointer=saver)
            )

        manager.get_agent = get_agent
        records = TurnRecords(database=database)
        clarifications = SimpleNamespace(clear=AsyncMock())
        executor = TurnExecutor(
            settings=settings, manager=manager, approvals=None,
            changes=SimpleNamespace(for_round=AsyncMock(return_value=None)),
            clarifications=clarifications, records=records, usage=TurnUsage(settings=settings), database=database,
        )
        turn = ChatTurn(settings=settings, manager=manager, intents=intents,
                        clarifications=clarifications, records=records, executor=executor)
        frames = [frame async for frame in turn.chat(session, message)]
        assert any(frame["type"] == "ai" and frame["content"] == "bound" for frame in frames), frames
        assert frames[-1] == {"type": "done"}
        assert [runtime.session_repo_id for runtime, _ in assemblies] == (
            [None, None, binding.id, binding.id] if qa_handoff else [None, binding.id]
        )
        intents.detect.assert_awaited_once()
        intents.choose_task_target.assert_not_awaited()
        async with database.session() as db:
            assert (await db.get(WorkTask, 9)).status == "active"
            if delivery:
                assert (await db.get(Plan, 79)).status == "failed"
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_direct_repository_target_scopes_runtime_without_mutating_session(tmp_path):
    from ai_coding_harness.server.turn.task_target import WorkTarget

    database = SQLiteTestDatabase(Settings(
        _env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'repo-target.sqlite3'}",
    ))
    await database.prepare()
    try:
        async with database.session() as db:
            row = await dao.create_session(db, public_id=uuid4())
            await dao.create_repository(
                db, session_id=row.id, owner="team", name="backend",
                url="https://gitee.com/team/backend",
            )
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="frontend",
                url="https://gitee.com/team/frontend",
            )
            backend, frontend = await list_bindings(db, row.id)
        session = Session(
            public_id=str(row.public_id), db_id=row.id, repo=RepoSpec(owner="team", repo="backend"),
            repo_url=backend.url, repositories=(backend, frontend),
        )
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
        runtime = SessionRuntime(sandbox=sandbox, backend=object())
        manager = object.__new__(SessionManager)
        manager._db = database
        manager._settings = Settings(_env_file=None)
        manager._store = manager._safety = None
        with pytest.raises(ValueError, match="请选择"):
            WorkTarget(requirement="检查")
        with pytest.raises(ValueError, match="未绑定"):
            await manager.prepare_repository_execution(session, runtime, binding_id=frontend.id + 1)
        sandbox.run.assert_not_awaited()

        target = WorkTarget(requirement="检查", session_repo_id=frontend.id)
        selected_session, selected_runtime = await manager.prepare_repository_execution(
            session, runtime, binding_id=target.session_repo_id,
        )
        assert selected_session.repo.repo == "frontend"
        assert selected_runtime.session_repo_id == frontend.id
        assert selected_runtime.repo_dir.endswith(f"/repos/repo-{frontend.id}")
        assert selected_runtime.sandbox is runtime.sandbox
        assert selected_runtime.backend is not runtime.backend
        assert frontend.url in sandbox.run.await_args.args[0]
        assert session.repo.repo == "backend"
        assert runtime.session_repo_id is None
    finally:
        await database.dispose()
