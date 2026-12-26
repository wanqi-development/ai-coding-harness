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
from langgraph.types import Command

from ai_coding_harness.agent.profiles import QA_FORM
from ai_coding_harness.agent.turn_context import TurnRequest, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import Plan, PlanCheckout, PlanRepository, PlanStep, User, WorkTask
from ai_coding_harness.server.intent import SOURCE_LLM, IntentDecision
from ai_coding_harness.server.turn.chat import ChatTurn
from ai_coding_harness.server.turn.records import TurnRecords
from ai_coding_harness.server.turn.resume import ResumeTurn
from ai_coding_harness.server.turn.runner import TurnExecutor
from ai_coding_harness.server.turn.usage import TurnUsage
from ai_coding_harness.session.manager import Session, SessionManager
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace, WorkspaceManager
from ai_coding_harness.tools.handoff import HandoffContext, build_handoff_tools
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delivery", "qa_handoff", "by_task"), [(True, False, False), (False, False, False), (True, True, False), (True, False, True)],
    ids=["short-reply-plan-79", "new-session-pr-39", "qa-handoff-plan-79", "explicit-task-plan-79"],
)
@pytest.mark.parametrize("direct", [False, True], ids=["interrupt", "direct"])
async def test_target_is_bound_inside_executor_ignoring_old_task_9(
    tmp_path, monkeypatch, delivery, qa_handoff, by_task, direct,
):
    settings = Settings(
        _env_file=None, database_url=postgres_url(), workspace_direct_binding_enabled=direct,
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    sha = "a" * 40
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            old = await dao.create_session(db, public_id=uuid4(), user_id=1)
            child = await dao.create_session(db, public_id=uuid4(), user_id=1)
            for row in (old, child):
                await add_binding(
                    db, session_id=row.id, platform="gitee", owner="team", name="backend",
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
                db.add(Plan(id=79, session_id=source.id,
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
                owner = Session(str(source.public_id), source.id, user_id=1, repositories={binding.id: binding})
                task = await dao.create_work_task(
                    db, session=owner, session_repo_id=binding.id, plan_id=79, title="frontend", requirement_summary="existing",
                    base_ref="master", branch=f"harness/plan-79-repo-{binding.repository_id}",
                )
                expected_task_id = task.id
            else:
                binding, = await list_bindings(db, source.id)
                db.add(WorkTask(
                    id=10, user_id=1, session_id=source.id, session_repo_id=binding.id, git_platform="gitee", owner="team",
                    repo="backend", requirement_summary="different task in the current session", status="active",
                ))
                expected_task_id = None
            repositories = repository_index(await list_bindings(db, source.id))

        session = Session(
            public_id=str(source.public_id), db_id=source.id, user_id=1,
            repositories=repositories,
        )
        sandbox = SimpleNamespace(run=AsyncMock(side_effect=(
            [SimpleNamespace(exit_code=0, stdout=f"master\n{sha}"), SimpleNamespace(exit_code=0)]
            if delivery else [SimpleNamespace(exit_code=0, stdout=f"__HARNESS_SYNCED__ {sha}", stderr="")]
        )))
        manager = object.__new__(SessionManager)
        manager._db, manager._settings = database, settings
        manager.workspaces = WorkspaceManager(settings=settings, database=database, store=None, safety=None)
        manager.ensure_runtime = AsyncMock(return_value=SandboxRuntime(sandbox=sandbox, backend=object()))
        client = SimpleNamespace(get_pull=AsyncMock(return_value={
            "number": 39, "state": "open", "title": "resume",
            "head": {"ref": "feature/approval", "sha": sha}, "base": {"ref": "master"},
        }))
        monkeypatch.setattr("ai_coding_harness.tools.git.build_git_client", lambda *_: client)
        previous = "方案 #79 已完成，A：继续验收，B：先暂停。" if delivery else "PR #39 待续接"
        message = "选 A" if delivery else "继续处理 39 号 PR 上的合并冲突"
        intents = SimpleNamespace(
            load_context=AsyncMock(return_value=TurnRequest(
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
        published = []

        def get_agent(runtime, scoped_session, profile):
            assemblies.append((runtime, scoped_session))
            if qa_handoff and profile.form == QA_FORM:
                handoff_tools = build_handoff_tools(HandoffContext(manager, settings, QA_FORM))

                def choose_handoff(state, config: RunnableConfig):
                    assert current_turn().task is None
                    return {"messages": [AIMessage(content="", tool_calls=[{
                        "id": "target-form", "name": "handoffTask",
                        "args": {"target_intent": "coding", "reason": "用户选择验收方案 #79"},
                    }])]}

                def report_handoff(state):
                    assert current_turn().task is None
                    assert "已交给「coding」形态完成" in state["messages"][-1].content
                    assert "bound" in state["messages"][-1].content
                    return {"messages": [AIMessage(content="bound")]}

                return (
                    StateGraph(MessagesState).add_node("select", choose_handoff)
                    .add_node("tools", ToolNode(handoff_tools)).add_node("report", report_handoff)
                    .add_edge(START, "select").add_edge("select", "tools").add_edge("tools", "report")
                    .compile(checkpointer=saver)
                )
            tools = build_work_task_tools(WorkTaskContext(database, scoped_session, bind_worktree=True))

            def select_tool(state, config: RunnableConfig):
                assert current_turn().task is None
                assert current_turn().workspace is None
                assert message in state["messages"][-1].content
                assert previous == current_turn().request.dialogue[-1]["content"]
                target = {"session_repo_id": binding.id, **({"plan_id": 79} if delivery else {"pr_number": 39})}
                args = {"target": target, "action": "verify" if delivery else "fix_pr", "requirement": "continue"}
                if by_task:
                    args = {"target": {"task_id": expected_task_id}, "action": "deliver"}
                return {"messages": [AIMessage(content="", tool_calls=[{
                    "id": "chosen-target", "name": "openWorkTask", "args": args,
                }])]}

            def report(state, config: RunnableConfig):
                turn = current_turn()
                assert (turn.runtime is not runtime) == direct
                assert ("chosen-target" in turn.binding_receipts) == direct
                published.append(turn.runtime)
                assert len([m for m in state["messages"] if getattr(m, "tool_call_id", None) == "chosen-target"]) == 1
                assert turn.task.task_id not in (None, 9)
                payload = turn.workspace.task_payload()
                assert turn.task.session_repo_id == payload["session_repo_id"] == binding.id
                assert turn.runtime.sandbox is sandbox
                assert payload["branch"] == turn.task.branch
                assert payload["base_ref"] == turn.task.base_ref
                if delivery:
                    assert turn.session.repo.repo == "frontend"
                    assert turn.task.repo_dir.endswith(f"/plans/plan-79/repo-{binding.repository_id}")
                    assert turn.task.task_id == expected_task_id
                else:
                    assert turn.task.task_id != 10
                    assert turn.task.repo_dir.endswith(f"/pulls/repo-{binding.repository_id}/pr-39")
                    assert turn.task.pr_number == 39
                    assert payload["session_id"] == child.id
                assert '"task_id"' in state["messages"][-1].content
                assert turn.task.repo_dir in state["messages"][-1].content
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
        turn = ChatTurn(settings=settings, database=database, manager=manager, intents=intents,
                        clarifications=clarifications, records=records, executor=executor)
        frames = [frame async for frame in turn.chat(session, message)]
        assert any(frame["type"] == "ai" and frame["content"] == "bound" for frame in frames), frames
        assert frames[-1] == {"type": "done"}
        builds = 2 if qa_handoff else 1
        expected = [None] * builds + ([] if direct else [binding.id] * builds)
        assert [r.task.session_repo_id if isinstance(r, Workspace) else None for r, _ in assemblies] == expected
        if not delivery:
            flow = ResumeTurn(settings=settings, database=database, manager=manager,
                                approvals=None, records=records, executor=executor)
            current = published[0].task
            execution = current.checkpoint()
            assert execution["pr_number"] == 39
            sandbox.run.side_effect = None
            sandbox.run.return_value = SimpleNamespace(exit_code=0, stdout=f"__HARNESS_SYNCED__ {sha}", stderr="")
            _, reopened = await flow._restore_workspace(session, assemblies[0][0], execution)
            assert reopened.task.task_id == current.task_id
            assert reopened.task.repo_dir == current.repo_dir
            assert reopened.sandbox is sandbox
            async with database.session() as db:
                original = await db.get(WorkTask, current.task_id)
                original.branch = "different-branch"
            with pytest.raises(ValueError, match="PR 工作区"):
                await flow._restore_workspace(session, assemblies[0][0], execution)
            async with database.session() as db:
                original = await db.get(WorkTask, current.task_id)
                original.status = "cancelled"
            with pytest.raises(ValueError, match="PR 工作区"):
                await flow._restore_workspace(session, assemblies[0][0], execution)
            async with database.session() as db:
                active = await dao.list_repository_tasks(db, session=session, session_repo_id=binding.id)
                assert [task.id for task in active] == [10]
        intents.detect.assert_awaited_once()
        intents.choose_task_target.assert_not_awaited()
        async with database.session() as db:
            assert (await db.get(WorkTask, 9)).status == "active"
            if delivery:
                assert (await db.get(Plan, 79)).status == "failed"
    finally:
        await database.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial_status", "operation", "checkout_ok", "already_bound"), [
    ("failed", "execute", True, False),
    ("pending", "resume", True, False),
    ("failed", "execute", False, False),
    ("failed", "execute", True, True),
    ("pending", "execute", True, True),
], ids=["retry-failed", "resume-already-reset", "preserve-pending-on-bind-failure",
        "retry-same-bound-task", "start-repaired-bound-plan"])
async def test_bound_plan_can_claim_steps_without_separate_start(initial_status, operation, checkout_ok, already_bound):
    import json

    from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
    from ai_coding_harness.tools.plan import build_plan_tools
    from tests.turn_context import tool_config, turn_context

    settings = Settings(_env_file=None, database_url=postgres_url())
    database = PostgresTestDatabase(settings)
    await database.prepare()
    try:
        sha = "a" * 40
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            row = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="backend",
                url="https://gitee.com/team/backend",
            )
            binding, = await list_bindings(db, row.id)
            session = Session(str(row.public_id), row.id, user_id=1, repositories={binding.id: binding})
            db.add(Plan(id=84, session_id=row.id, format_version=2, status=initial_status, content="acceptance"))
            await db.flush()
            db.add(PlanRepository(plan_id=84, session_repo_id=binding.id, position=1))
            db.add(PlanCheckout(plan_id=84, session_repo_id=binding.id, base_ref="main", base_commit=sha))
            bygone = {"attempts": [{"attempt": 1, "status": "failed"}]}
            complete = {"checks": [{"criterion": 1, "observation": "build passed"}]}
            db.add_all([
                PlanStep(plan_id=84, step_id="Build", position=1, goal="Build", status="done",
                         session_repo_id=binding.id, depends_on=[], write_scope=[], done_criteria=["build"],
                         evidence=complete),
                PlanStep(plan_id=84, step_id="Acceptance", position=2, goal="Acceptance", status=initial_status,
                         session_repo_id=binding.id, depends_on=["Build"], write_scope=[], done_criteria=["test"],
                         evidence=bygone if initial_status == "failed" else {"reset_history": [{"evidence": bygone}]}),
            ])
            original = await dao.create_work_task(
                db, session=session, session_repo_id=binding.id, plan_id=84, title="Acceptance",
                requirement_summary="existing", base_ref="main", branch=f"harness/plan-84-repo-{binding.repository_id}",
            )
            task_id = original.id

        # PlanCheckout already pins the base. Only worktree validation calls the sandbox.
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0 if checkout_ok else 1)))
        runtime = SandboxRuntime(sandbox=sandbox, backend=object())
        manager = SimpleNamespace(workspaces=WorkspaceManager(
            settings=settings, database=database, store=None, safety=None,
        ))
        records = TurnRecords(database=database)
        target = WorkTarget(task_id=task_id, operation=operation, requirement="retry acceptance")
        if already_bound:
            from ai_coding_harness.session.task_context import TaskContext

            runtime = Workspace(sandbox, runtime.backend, TaskContext(
                session.db_id, binding.id, "/project/plans/plan-84/repo-2", task_id=task_id,
                plan_id=84, operation="execute", branch=original.branch, base_ref="main",
            ))
            session = session.for_repository(binding.id)
            target = WorkTarget(plan_id=84, operation=operation, requirement="retry acceptance")
        if initial_status == "failed":
            with pytest.raises(ValueError, match='openWorkTask.*operation="execute"'):
                await bind_work_target(
                    manager, database, records, session, runtime, target.model_copy(update={"operation": "resume"}),
                )
            async with database.session() as db:
                assert (await db.get(Plan, 84)).status == "failed"
                assert (await db.get(PlanStep, (84, "Acceptance"))).evidence == bygone
            sandbox.run.assert_not_awaited()
        if checkout_ok:
            scoped, workspace = await bind_work_target(manager, database, records, session, runtime, target)
            assert workspace.task.task_id == task_id and workspace.task.operation == operation
            assert workspace.task_payload()["plan_status"] == "executing"
            if already_bound:
                assert workspace.task.repo_dir == runtime.task.repo_dir
                sandbox.run.assert_not_awaited()
            # A new transaction must see the restart before any Coder tool has run.
            async with database.session() as db:
                plan = await db.get(Plan, 84)
                assert plan.status == "executing" and plan.started_at and plan.finished_at is None
                step = await db.get(PlanStep, (84, "Acceptance"))
                assert step.status == "pending" and step.execution_token is None
                assert len(step.evidence["reset_history"]) == 1
            graph_context = turn_context(task=workspace.task, session=scoped)
            graph_context.plan.bind(84)
            coder = {tool.name: tool for tool in build_plan_tools(database, scoped, settings, reader="coder")}
            claim = json.loads(await coder["recordPlanStep"].ainvoke(
                {"plan_id": 84, "step_id": "Acceptance", "status": "running"}, config=tool_config(graph_context),
            ))
            assert claim["status"] == "running" and claim["execution_token"]
        else:
            with pytest.raises(ValueError, match="验证方案 worktree"):
                await bind_work_target(manager, database, records, session, runtime, target)

        async with database.session() as db:
            plan = await db.get(Plan, 84)
            step = await db.get(PlanStep, (84, "Acceptance"))
            assert (plan.status, bool(plan.started_at)) == (("executing", True) if checkout_ok else ("pending", False))
            assert (step.status, bool(step.execution_token)) == (("running", True) if checkout_ok else ("pending", False))
            assert step.evidence["reset_history"][0]["evidence"] == bygone
            done = await db.get(PlanStep, (84, "Build"))
            assert done.status == "done" and done.evidence == complete
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_direct_repository_target_scopes_runtime_without_mutating_session(tmp_path):
    import json
    from dataclasses import asdict

    from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
    from ai_coding_harness.session.task_context import TaskContext

    database = PostgresTestDatabase(Settings(
        _env_file=None, database_url=postgres_url(),
    ))
    await database.prepare()
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            row = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="backend",
                url="https://gitee.com/team/backend",
            )
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="frontend",
                url="https://gitee.com/team/frontend",
            )
            backend, frontend = await list_bindings(db, row.id)
        session = Session(
            public_id=str(row.public_id), db_id=row.id, user_id=row.user_id,
            repositories={backend.id: backend, frontend.id: frontend},
        )
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
        runtime = SandboxRuntime(sandbox=sandbox, backend=object())
        manager = object.__new__(SessionManager)
        manager._db = database
        manager._settings = Settings(_env_file=None)
        manager.workspaces = WorkspaceManager(settings=manager._settings, database=database, store=None, safety=None)
        with pytest.raises(ValueError, match="请选择"):
            WorkTarget(requirement="检查")
        with pytest.raises(ValueError, match="未绑定"):
            await manager.workspaces.prepare_repository(session, runtime, binding_id=frontend.id + 1)
        sandbox.run.assert_not_awaited()

        target = WorkTarget(requirement="检查", session_repo_id=frontend.id)
        selected_session, selected_runtime = await bind_work_target(
            manager, database, None, session, runtime, target,
        )
        assert selected_runtime.task == TaskContext(
            session.db_id, frontend.id, selected_runtime.task.repo_dir, operation="verify",
        )
        assert TaskContext(**json.loads(json.dumps(asdict(selected_runtime.task)))) == selected_runtime.task
        assert selected_session.repo.repo == "frontend"
        assert selected_runtime.task.session_repo_id == frontend.id
        assert selected_runtime.task.repo_dir.endswith(f"/repos/repo-{frontend.repository_id}")
        assert selected_runtime.sandbox is runtime.sandbox
        assert selected_runtime.backend is not runtime.backend
        assert frontend.url in sandbox.run.await_args.args[0]
        assert session.repo is None
        assert not hasattr(runtime, "task")
        _, other = await manager.workspaces.prepare_repository(session, runtime, binding_id=backend.id)
        assert other.sandbox is selected_runtime.sandbox
        assert other.backend is not selected_runtime.backend
        sandbox.run.reset_mock()
        sandbox.run.return_value = SimpleNamespace(exit_code=0, stdout="", stderr="")
        for workspace in (selected_runtime, other, selected_runtime):
            await workspace.backend.default.aexecute("pwd")
        assert [call.kwargs["cwd"] for call in sandbox.run.await_args_list] == [
            selected_runtime.task.repo_dir, f"{manager._settings.sandbox_project_dir}/{backend.checkout_subdir}",
            selected_runtime.task.repo_dir,
        ]
        async with database.session() as db:
            assert not await dao.list_repository_tasks(db, session=session, session_repo_id=frontend.id)
    finally:
        await database.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("multi", [False, True], ids=["explicit-single", "explicit-second"])
@pytest.mark.parametrize("change_kind", ["documentation", "git"])
async def test_plain_task_is_bound_once_and_reopened_by_exact_id(tmp_path, multi, change_kind):
    import json
    from dataclasses import replace

    from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target

    settings = Settings(_env_file=None, database_url=postgres_url())
    database = PostgresTestDatabase(settings)
    await database.prepare()
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            row = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="backend", url="https://gitee.com/team/backend",
            )
            if multi:
                await add_binding(
                    db, session_id=row.id, platform="gitee", owner="team", name="frontend",
                    url="https://gitee.com/team/frontend",
                )
            bindings = await list_bindings(db, row.id)
        binding = bindings[-1]
        session = Session(
            str(row.public_id), row.id,
            user_id=1, repositories=repository_index(bindings),
        )
        manager = SimpleNamespace(workspaces=WorkspaceManager(
            settings=settings, database=database, store=None, safety=None,
        ))
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
        runtime = SandboxRuntime(sandbox=sandbox, backend=object())
        saver = InMemorySaver()
        config = {"configurable": {"thread_id": session.public_id}}

        def graph(scoped):
            tools = build_work_task_tools(WorkTaskContext(
                database, scoped, bind_worktree=True,
            ))
            return (StateGraph(MessagesState).add_node("tools", ToolNode(tools))
                    .add_edge(START, "tools").compile(checkpointer=saver))

        args = {"requirement_summary": "document or deliver", "relation": "new", "title": "example", "base_ref": "main",
                "operation": "execute", "change_kind": change_kind}
        if not multi:
            [open_task] = [item for item in build_work_task_tools(
                WorkTaskContext(database, session, bind_worktree=True),
            ) if item.name == "openWorkTask"]
            assert "请明确指定" in await open_task.ainvoke(args)
            sandbox.run.assert_not_awaited()
        args["session_repo_id"] = binding.id
        call = AIMessage(content="", tool_calls=[{"name": "openWorkTask", "args": args, "id": "open"}])
        agent = graph(session)
        await agent.ainvoke({"messages": [call]}, config)
        pending, = (await agent.aget_state(config)).interrupts
        scoped, workspace = await bind_work_target(
            manager, database, None, session, runtime, WorkTarget.model_validate(pending.value),
        )
        assert workspace.task.task_id and workspace.task.session_repo_id == binding.id
        assert workspace.task_payload()["title"] == "example" and workspace.task.base_ref == "main"
        result = {**workspace.task_payload(), "worktree": workspace.task.repo_dir}
        replay = await graph(scoped).ainvoke(Command(resume={pending.id: result}), config)
        assert json.loads(replay["messages"][-1].content) == result
        async with database.session() as db:
            task, = await dao.list_repository_tasks(db, session=session, session_repo_id=binding.id)
            assert task.id == workspace.task.task_id
            task.current_summary = "updated"
        flow = ResumeTurn(settings=settings, database=database, manager=manager,
                            approvals=None, records=None, executor=None)
        execution = workspace.task.checkpoint()
        _, restored = await flow._restore_workspace(session, runtime, execution)
        assert restored.task == workspace.task
        assert restored.task_payload()["current_summary"] == "updated"
        _, resumed = await bind_work_target(
            manager, database, None, session, runtime,
            WorkTarget(session_repo_id=binding.id, relation="same", requirement="continue", operation="execute"),
        )
        assert resumed.task.task_id == task.id
        for operation in ("verify", "execute"):
            _, resumed = await bind_work_target(
                manager, database, None, session, resumed,
                WorkTarget(task_id=task.id, relation="same", requirement="原任务诊断后继续", operation=operation),
            )
            assert resumed.task.task_id == task.id
            assert resumed.task.operation == operation
            assert resumed.task.repo_dir == workspace.task.repo_dir
        with pytest.raises(ValueError, match="工作区"):
            await flow._restore_workspace(replace(session, db_id=session.db_id + 1), runtime, execution)
        with pytest.raises(ValueError, match="工作区"):
            await flow._restore_workspace(session, runtime, {**execution, "session_repo_id": binding.id + 1})
        async with database.session() as db:
            (await db.get(WorkTask, task.id)).status = "cancelled"
        with pytest.raises(ValueError, match="工作区"):
            await flow._restore_workspace(session, runtime, execution)
        async with database.session() as db:
            assert not await dao.list_repository_tasks(db, session=session, session_repo_id=binding.id)
    finally:
        await database.dispose()


async def test_task_updates_use_native_workspace_and_checkpoint_latest_binding():
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.tools.work_task import _set_task
    from tests.turn_context import turn_context

    session = SimpleNamespace(db_id=1)
    original = TaskContext(1, 8, "/plans/79/repo-8", task_id=12, plan_id=79, operation="verify")
    context = turn_context(task=original, session=session)
    tools = WorkTaskContext(None, session, workspace=context.workspace)
    backend = context.runtime.backend

    def update(state):
        assert current_turn() is context
        _set_task(tools, {
            "task_id": 12, "session_repo_id": 8, "plan_id": 79, "pull_request_id": 39,
            "branch": "feature/test", "base_ref": "main", "current_summary": "updated",
        })
        assert tools.task is context.task
        other = turn_context(task=TaskContext(1, 9, "/other", task_id=15), session=session)
        stale = WorkTaskContext(None, session, workspace=other.workspace)
        assert not stale.matches(12) and not stale.matches(15)
        assert context.task.delivery_only
        assert context.task.checkpoint()["pull_request_id"] == 39
        assert context.workspace.task_payload()["current_summary"] == "updated"
        assert context.workspace.backend is backend
        assert original.pull_request_id is None
        return {"messages": []}

    graph = StateGraph(MessagesState).add_node("update", update).add_edge(START, "update").compile()
    await graph.ainvoke({"messages": []}, context=context)


def test_workspace_payload_cannot_override_verified_identity():
    from ai_coding_harness.session.task_context import TaskContext
    from tests.turn_context import turn_context

    bound = TaskContext(1, 8, "/repo", task_id=12, plan_id=79)
    context = turn_context(task=bound, details={"task_id": 9, "plan_id": 7, "session_repo_id": 4})
    payload = context.workspace.task_payload()
    assert (payload["task_id"], payload["plan_id"], payload["session_repo_id"]) == (12, 79, 8)
    assert turn_context(task=TaskContext(1, 8, "/repo"), details=payload).workspace.task_payload() is None
