"""Integration checks for native task delegation and QA evidence access."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from deepagents.backends.protocol import ExecuteResponse
from deepagents.backends.state import StateBackend
from deepagents.middleware.subagents import SubAgentMiddleware
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, Interrupt
from sqlalchemy import select

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.execution_audit import (
    ExecutionAuditMiddleware,
    ExecutionModelAuditMiddleware,
)
from ai_coding_harness.agent.middleware.fallback import FallbackMiddleware
from ai_coding_harness.agent.middleware.guard import LoopGuardMiddleware
from ai_coding_harness.agent.prompts import QA_AGENT_PROMPT
from ai_coding_harness.config import Settings
from ai_coding_harness.db import AgentSession
from ai_coding_harness.db.dao.execution_runs import ExecutionStatus, transition
from ai_coding_harness.db.models import ExecutionEvent, ExecutionRun
from ai_coding_harness.observability.execution_audit import (
    AUDIT_RUN_METADATA_KEY,
    ExecutionRecorder,
)
from ai_coding_harness.observability.tool_audit_policy import tool_evidence
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.output_run_context import (
    ExecutionOutcome,
    current_execution_id,
    current_execution_outcome,
    current_logical_run,
)
from ai_coding_harness.server.turn import execution_scope
from ai_coding_harness.server.turn.continuation import TurnContinuation
from ai_coding_harness.server.turn.runner import TurnExecutor
from ai_coding_harness.tools.execution_audit import build_execution_audit_tools
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.turn_context import turn_context
from tests.v3_events import aiter, text


class _FakeModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class _DisconnectedModel(_FakeModel):
    async def _agenerate(self, *args, **kwargs):
        raise ConnectionError("primary unavailable")


@pytest.mark.parametrize("paused", [False, True])
async def test_closing_executor_preserves_snapshots_only_after_approval(monkeypatch, paused):
    context = turn_context(session=SimpleNamespace(public_id="thread-1"))
    from ai_coding_harness.agent.pr_state import PrState

    context.pr.review_snapshot_dirs.add("/review/snapshot")
    for key in (1, 2):
        context.repository_pr[key] = PrState(review_snapshot_dirs={f"/review/{key}-a", f"/review/{key}-b"})
    executor = TurnExecutor(
        settings=Settings(_env_file=None), manager=Mock(), approvals=Mock(), changes=Mock(),
        clarifications=Mock(), records=Mock(), usage=Mock(),
    )
    calls = []

    async def run_graph(execution, graph, **kwargs):
        try:
            if paused:
                execution.mark_paused()
            yield {"type": "approval"} if paused else {"type": "ai"}
        finally:
            calls.append("close")

    async def cleanup(backend, pr):
        calls.append("cleanup")

    monkeypatch.setattr(executor._graph_runner, "run", run_graph)
    monkeypatch.setattr(execution_scope, "cleanup_pr_review_snapshots", cleanup)
    outcome = ExecutionOutcome()
    token = current_execution_outcome.set(outcome)
    try:
        stream = executor.execute(context, "coding", (), agent=Mock(), graph_input={})
        assert await anext(stream) == ({"type": "approval"} if paused else {"type": "ai"})
        await stream.aclose()
    finally:
        current_execution_outcome.reset(token)

    assert calls == (["close"] if paused else ["close", "cleanup", "cleanup", "cleanup"])
    assert outcome.status == ExecutionStatus.CANCELLED
    assert context.execution_audit is None


async def test_graph_approval_saves_paused_output_before_done():
    class PausingStream:
        def __aiter__(self):
            return aiter([text("draft")])

        async def interrupts(self):
            return (Interrupt({"kind": "git_approval", "approval_id": "approval-1"}, id="graph-1"),)

    context = turn_context(session=SimpleNamespace(public_id="thread-1"))
    context.request.message = "request"
    approvals = Mock(bind_interrupt=AsyncMock(return_value={"id": "approval-1"}))
    records = Mock(save_output_snapshot=AsyncMock(return_value=1))
    executor = TurnExecutor(
        settings=Settings(_env_file=None), manager=Mock(), approvals=approvals, changes=Mock(),
        clarifications=Mock(), records=records, usage=Mock(snapshot=Mock(return_value={})),
    )
    agent = Mock(astream_events=AsyncMock(return_value=PausingStream()))
    outcome = ExecutionOutcome()
    outcome_token = current_execution_outcome.set(outcome)
    run_token = current_logical_run.set("run-1")
    try:
        stream = executor.execute(context, "coding", (), agent=agent, graph_input={})
        assert (await anext(stream))["type"] == "progress_text"
        assert await anext(stream) == {"type": "approval", "approval": {"id": "approval-1"}}
        approvals.bind_interrupt.assert_awaited_once()
        assert approvals.bind_interrupt.await_args.args == (context.session, "approval-1", "graph-1")
        assert approvals.bind_interrupt.await_args.kwargs["text"] == "draft"
        records.save_output_snapshot.assert_not_awaited()

        assert await anext(stream) == {"type": "done", "paused": True}
        assert records.save_output_snapshot.await_args.args[:3] == (context.session, "run-1", "draft")
        assert records.save_output_snapshot.await_args.kwargs == {"status": "paused"}
        assert [frame async for frame in stream] == []
    finally:
        await stream.aclose()
        current_logical_run.reset(run_token)
        current_execution_outcome.reset(outcome_token)
    assert outcome.status == ExecutionStatus.PAUSED


async def test_pause_and_resume_keep_distinct_executions_under_one_logical_run(monkeypatch):
    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    logical_id, first_id, resume_id = (uuid4().hex for _ in range(3))
    thread = uuid4()
    logical_token = current_logical_run.set(logical_id)
    try:
        async with database.session() as db:
            session = AgentSession(public_id=thread)
            db.add(session)
            await db.flush()
            session_id = session.id

        context = turn_context(session=SimpleNamespace(db_id=session_id, public_id=thread))
        executor = TurnExecutor(
            settings=Settings(_env_file=None), manager=Mock(_checkpointer=None), approvals=Mock(), changes=Mock(),
            clarifications=Mock(), records=Mock(record=AsyncMock(), save_output_snapshot=AsyncMock()),
            usage=Mock(snapshot=Mock(return_value={})), database=database,
        )

        async def run_graph(execution, graph, **kwargs):
            audit = execution.context.execution_audit
            resuming = isinstance(graph.graph_input, Command)
            await audit.start_record(
                kind="decision", actor="main", name="resume" if resuming else "pause",
                status="success",
            )
            if not resuming:
                execution.mark_paused()
                yield {"type": "approval", "approval": {"id": "approval-1"}}

        monkeypatch.setattr(executor._graph_runner, "run", run_graph)
        continuation = TurnContinuation.from_details({"audit_run_id": str(uuid4())})
        for execution_id, saved in ((first_id, None), (resume_id, continuation)):
            async with database.session() as db:
                job_delivery.stage(
                    db, execution_id=execution_id, session_id=session_id, thread_id=str(thread),
                    run_id=logical_id, execution_type="resume" if saved else "chat",
                    payload={"decision": "allow"} if saved else {"message": "hello"},
                )
                assert await transition(
                    db, execution_id=execution_id, session_id=session_id,
                    expected=(ExecutionStatus.QUEUING,), status=ExecutionStatus.RUNNING,
                    started_at=datetime.now(UTC), job_payload=None, next_attempt_at=None,
                )
            outcome = ExecutionOutcome()
            outcome_token = current_execution_outcome.set(outcome)
            token = current_execution_id.set(execution_id)
            try:
                frames = [frame async for frame in executor.execute(
                    context, "coding", (), agent=Mock(),
                    graph_input=Command(resume={"graph-1": "allow"}) if saved else {}, continuation=saved,
                )]
                if saved:
                    assert [frame["type"] for frame in frames] == ["ai", "usage"]
                    assert "未取得可确认的执行结论" in frames[0]["content"]
                    assert frames[-1] == {"type": "usage", "usage": {}}
                else:
                    assert frames == [
                        {"type": "approval", "approval": {"id": "approval-1"}},
                        {"type": "done", "paused": True},
                    ]
            finally:
                current_execution_id.reset(token)
                current_execution_outcome.reset(outcome_token)
            async with database.session() as db:
                assert await transition(
                    db, execution_id=execution_id, session_id=session_id,
                    expected=(ExecutionStatus.RUNNING,), status=outcome.status, finished_at=datetime.now(UTC),
                )

        tools = {item.name: item for item in build_execution_audit_tools(
            database, session_id=session_id, thread_id=str(thread),
        )}
        listing = await tools["list_execution_runs"].ainvoke({})
        assert [item["run_id"] for item in listing["runs"]] == [logical_id]
        summary = await tools["get_execution_summary"].ainvoke({"run_id": logical_id})
        assert [
            (item["execution_id"], item["execution_type"], item["status"])
            for item in summary["executions"]
        ] == [(first_id, "chat", "paused"), (resume_id, "resume", "completed")]
        events = await tools["list_execution_events"].ainvoke({"run_id": logical_id})
        assert [item["name"] for item in events["events"]] == ["pause", "resume"]
        assert all(item["status"] == "success" for item in events["events"])
        physical = await tools["list_execution_events"].ainvoke({"run_id": first_id})
        assert [item["name"] for item in physical["events"]] == ["pause"]
        async with database.session() as db:
            resumed = await db.get(ExecutionRun, resume_id)
            assert (resumed.status, resumed.job_payload, resumed.next_attempt_at) == ("completed", None, None)
    finally:
        current_logical_run.reset(logical_token)
        await database.dispose()


async def test_repeat_guard_records_blocked_arguments_before_tool_body():
    audit = Mock(
        spec=ExecutionRecorder, terms=(),
        start_record=AsyncMock(side_effect=count(1)), finish_record=AsyncMock(),
    )

    context = turn_context()
    context.execution_audit = audit
    executed = []

    @tool
    def readPlanStep(plan_id: int, step_id: str) -> str:
        """Read one step from a confirmed plan."""
        executed.append((plan_id, step_id))
        return "success"

    args = {"plan_id": 77, "step_id": "workflow"}
    model = _FakeModel(
        messages=iter(
            AIMessage(content="", tool_calls=[{"name": "readPlanStep", "id": str(i), "args": args}])
            for i in range(1, 4)
        )
    )
    agent = create_agent(
        model,
        tools=[readPlanStep],
        middleware=[
            ExecutionAuditMiddleware("coder"),
            LoopGuardMiddleware(agent="coder", repeats=2),
            ExecutionModelAuditMiddleware("coder"),
        ],
    )
    with pytest.raises(TurnStop):
        await agent.ainvoke(
            {"messages": [("user", "Check the plan")]},
            context=context,
        )
    starts = audit.start_record.await_args_list
    tools = {
        event_id: call.kwargs
        for event_id, call in enumerate(starts, start=1)
        if call.kwargs["kind"] == "tool"
    }
    finishes = [
        call for call in audit.finish_record.await_args_list if call.args[0] in tools
    ]
    assert executed == [(77, "workflow")]
    assert all(call.kwargs["kind"] != "decision" for call in starts)
    assert [item["call_id"] for item in tools.values()] == ["1", "2", "3"]
    assert all(item["detail"]["input"] == args for item in tools.values())
    assert [call.args[0] for call in finishes] == list(tools)
    assert [call.kwargs["status"] for call in finishes] == ["success", "error", "blocked"]
    assert finishes[-1].kwargs["detail"]["repeats"] == 3


@pytest.mark.parametrize("name", ["get_user_preferences", "save_user_preference", "delete_user_preference"])
def test_preference_audit_keeps_metadata_only(name):
    args = {"key": "git.branch", "content": "private-input"}
    for payload in ({"status": "read", "entries": [{"content": "private-body"}]}, "private-error"):
        message = ToolMessage(content=json.dumps(payload), tool_call_id="pref")
        status, detail, full = tool_evidence(name, args, message, (), call_id="pref")
        assert full is None and "private-" not in str(detail)
        assert detail["input"] == {"mode": "key", "key": "git.branch"}
        if isinstance(payload, dict):
            assert detail["output"] == {"status": "read", "entry_count": 1, "cached": True}
        else:
            assert status == "rejected"


def test_tool_policies_keep_full_content_only_where_configured():
    read = ToolMessage(content="private file contents", tool_call_id="read")
    status, summary, full = tool_evidence(
        "read_file", {"file_path": "sample.py"}, read, (), call_id="read"
    )
    assert status == "success"
    assert summary["output"] == {
        "chars": 21,
        "lines": 1,
        "sha256": sha256(b"private file contents").hexdigest(),
    }
    assert full is None

    plan = ToolMessage(content="前置步骤尚未验收：workflow。", tool_call_id="plan")
    status, _, full = tool_evidence(
        "readPlanStep", {"plan_id": 77, "step_id": "acceptance"}, plan, (), call_id="plan"
    )
    assert status == "blocked"
    assert full == {"input": {"plan_id": 77, "step_id": "acceptance"}, "output": plan.content}

    result = ToolMessage(content="failure", tool_call_id="run", artifact={"exit_code": 7})
    status, summary, full = tool_evidence(
        "execute", {"command": "mvn test"}, result, (), call_id="run"
    )
    assert status == "error"
    assert summary["output"]["exit_code"] == 7
    assert full is None

    todos = [{"content": "核验测试", "status": "completed"}]
    result = Command(update={"todos": todos})
    status, _, full = tool_evidence("write_todos", {"todos": todos}, result, (), call_id="todos")
    assert status == "success"
    assert full == {"input": {"todos": todos}, "output": todos}


@pytest.mark.parametrize(("code", "status"), [(7, "error"), (-1, "error"), (0, "success"), (None, "unavailable")])
def test_command_audit_uses_only_sandbox_exit_code(code, status):
    from ai_coding_harness.tools.command_execute import _reply

    history = "[Command failed with exit code 9]" if code == 0 else "[Command succeeded with exit code 0]"
    output = history + "\n" + "x" * 1000
    result = _reply(ExecuteResponse(output=output, exit_code=code, truncated=True), "run")
    suffix = "" if code is None else f"\n[Command {'failed' if code else 'succeeded'} with exit code {code}]"
    assert result.content == output + suffix + "\n[Output was truncated due to size limits]"
    assert result.artifact == {"exit_code": code}
    wrapped = Command(update={"messages": [ToolMessage(content="other", tool_call_id="other"), result]})
    actual, detail, full = tool_evidence("execute", {}, wrapped, (), call_id="run")
    assert actual == status and full is None
    assert detail["output"].get("exit_code") == code
    if code:
        assert detail["output"]["error"] == output[:800]


@pytest.mark.parametrize("artifact", [None, {}, {"exit_code": "0"}, {"exit_code": False}])
def test_command_without_valid_exit_code_never_implies_success(artifact):
    message = ToolMessage(content="[Command succeeded with exit code 0]", tool_call_id="x", artifact=artifact)
    status, detail, _ = tool_evidence("execute", {}, message, (), call_id="x")
    assert status == "unavailable" and "exit_code" not in detail["output"]
    rejected = message.model_copy(update={"status": "error"})
    status, detail, _ = tool_evidence("execute", {}, rejected, (), call_id="x")
    assert status == "error" and "exit_code" not in detail["output"]


async def test_command_audit_survives_redaction_and_git_receipt(monkeypatch):
    from ai_coding_harness.agent.middleware import boundary, redaction
    from ai_coding_harness.safety.policy import policy_for
    from ai_coding_harness.tools.command_execute import _reply

    monkeypatch.setattr(redaction, "get_redact_terms", lambda: ("private-value",))
    monkeypatch.setattr(boundary, "reconcile_git", AsyncMock(return_value={"latest_commit_sha": "a" * 40}))
    middleware = boundary.BoundaryMiddleware(policy_for("coder"))
    turn = SimpleNamespace(task=SimpleNamespace(pull_request_id=None))
    result = _reply(ExecuteResponse(output="private-value", exit_code=3), "run")
    redacted = await redaction.RedactionMiddleware().awrap_tool_call(None, AsyncMock(return_value=result))
    message = await middleware._tracked_git(None, AsyncMock(return_value=redacted), turn, {"commit"})
    assert "private-value" not in message.text and "任务提交" in message.text
    assert message.artifact == {"exit_code": 3}
    status, detail, _ = tool_evidence("execute", {}, message, (), call_id="run")
    assert status == "error" and detail["output"]["exit_code"] == 3


async def test_post_check_failure_keeps_actual_exit_code_and_error_status(monkeypatch):
    from ai_coding_harness.agent.middleware import boundary
    from ai_coding_harness.safety.policy import policy_for
    from ai_coding_harness.tools.command_execute import _reply

    guard = SimpleNamespace(check=AsyncMock(side_effect=[None, boundary.WorkspaceMismatch("changed")]))
    monkeypatch.setattr(boundary.TaskGit, "bound", lambda *_: guard)
    turn = SimpleNamespace(session=None, workspace=SimpleNamespace(sandbox=None), task=SimpleNamespace(pull_request_id=None))
    request = SimpleNamespace(tool_call={"name": "execute", "id": "run"})
    handler = AsyncMock(return_value=_reply(ExecuteResponse(output="done", exit_code=0), "run"))
    middleware = boundary.BoundaryMiddleware(policy_for("coder"))
    message = await middleware._guarded(request, handler, turn, "execute", {"command": "pwd"})
    status, detail, _ = tool_evidence("execute", {}, message, (), call_id="run")
    assert status == "error" and detail["output"]["exit_code"] == 0


async def test_command_exception_has_no_exit_code(monkeypatch):
    audit = Mock(spec=ExecutionRecorder, terms=(), start_record=AsyncMock(return_value=1), finish_record=AsyncMock())
    monkeypatch.setattr("ai_coding_harness.agent.middleware.execution_audit.current_recorder", lambda: audit)
    request = SimpleNamespace(tool_call={"name": "execute", "id": "run", "args": {"command": "pwd"}})
    with pytest.raises(TimeoutError):
        await ExecutionAuditMiddleware("coder").awrap_tool_call(request, AsyncMock(side_effect=TimeoutError()))
    record = audit.finish_record.await_args.kwargs
    assert record["status"] == "error" and "exit_code" not in record["detail"].get("output", {})


async def test_native_task_collects_delegated_events_and_scopes_qa_reads(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    try:
        async with database.session() as db:
            session = AgentSession(public_id=uuid4())
            db.add(session)
            await db.flush()
            session_id = session.id
            thread = str(session.public_id)

        marker = "test-sensitive-value-54321"
        execution_id = uuid4().hex
        now = datetime.now(UTC)
        async with database.session() as db:
            db.add(ExecutionRun(
                id=execution_id, run_id=execution_id, execution_type="chat", session_id=session_id,
                thread_id=thread, project="owner/project", intent="coding", status=ExecutionStatus.RUNNING,
                created_at=now, started_at=now,
            ))
        record = ExecutionRecorder(database, execution_id=execution_id, logical_run_id=execution_id, terms=(marker,))
        checkpointer = InMemorySaver()

        running_event_ids = {}

        @tool
        async def readPlanStep(plan_id: int, step_id: str) -> str:
            """Read one step from a confirmed plan."""
            async with database.session() as db:
                running = await db.scalars(
                    select(ExecutionEvent).where(
                        ExecutionEvent.execution_id == record.execution_id,
                        ExecutionEvent.kind == "tool",
                        ExecutionEvent.status == "running",
                    )
                )
                running_event_ids.update((row.name, row.id) for row in running)
            return json.dumps({"plan_id": plan_id, "step_id": step_id, "status": "pending"})

        coder = create_agent(
            _FakeModel(
                messages=iter(
                    [
                        AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "readPlanStep",
                                    "id": "plan",
                                    "args": {"plan_id": 77, "step_id": "test"},
                                }
                            ],
                        ),
                        AIMessage(content="Coder result"),
                    ]
                )
            ),
            tools=[readPlanStep],
            middleware=[ExecutionAuditMiddleware("coder"), ExecutionModelAuditMiddleware("coder")],
        )
        supervisor = create_agent(
            _FakeModel(
                messages=iter(
                    [
                        AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "task",
                                    "id": "delegated-1",
                                    "args": {
                                        "subagent_type": "coder",
                                        "description": f"Validate step {marker} " + "x" * 5_000,
                                    },
                                }
                            ],
                        ),
                        AIMessage(content="Done"),
                    ]
                )
            ),
            checkpointer=checkpointer,
            middleware=[
                ExecutionAuditMiddleware("main"),
                ExecutionModelAuditMiddleware("main"),
                SubAgentMiddleware(
                    backend=StateBackend,
                    subagents=[
                        {
                            "name": "coder",
                            "description": "Validate a step",
                            "runnable": coder,
                        }
                    ],
                ),
            ],
        )
        try:
            context = turn_context()
            context.execution_audit = record
            await supervisor.ainvoke(
                {"messages": [("user", "Validate the plan")]},
                {
                    "configurable": {
                        "thread_id": thread,
                    },
                    "metadata": {AUDIT_RUN_METADATA_KEY: record.execution_id},
                }, context=context,
            )
        finally:
            async with database.session() as db:
                assert await transition(
                    db, execution_id=execution_id, session_id=session_id, expected=(ExecutionStatus.RUNNING,),
                    status=ExecutionStatus.COMPLETED, finished_at=datetime.now(UTC), task_id=8, stop_detail={},
                )
            await record.finish()

        async with database.session() as db:
            run = await db.get(ExecutionRun, record.execution_id)
            assert (run.session_id, run.thread_id, run.project) == (session_id, thread, "owner/project")
            agent_events = await db.scalars(
                select(ExecutionEvent).where(
                    ExecutionEvent.execution_id == record.execution_id,
                    ExecutionEvent.kind == "agent",
                    ExecutionEvent.actor == "main",
                ).order_by(ExecutionEvent.id)
            )
            assert [(event.status, event.detail) for event in agent_events] == [
                ("started", {}), ("completed", {}),
            ]
            finished = await db.scalars(
                select(ExecutionEvent).where(
                    ExecutionEvent.execution_id == record.execution_id,
                    ExecutionEvent.kind == "tool",
                )
            )
            rows = list(finished)
        assert len(rows) == 2
        assert set(running_event_ids) == {"task", "readPlanStep"}
        assert running_event_ids == {row.name: row.id for row in rows}
        assert all(row.status == "success" and row.duration_ms is not None for row in rows)

        tools = {
            item.name: item
            for item in build_execution_audit_tools(
                database,
                session_id=session_id,
                thread_id=thread,
                checkpointer=checkpointer,
            )
        }
        listing = await tools["list_execution_runs"].ainvoke({})
        assert listing["runs"][0]["task_id"] == 8
        summary = await tools["get_execution_summary"].ainvoke({"run_id": record.execution_id})
        assert summary["summary_status"] == "ready"
        async with database.session() as db:
            saved = await db.get(ExecutionRun, record.execution_id)
            assert saved.summary["counts"] == summary["counts"]
            saved.summary = None
        assert await tools["get_execution_summary"].ainvoke({"run_id": record.execution_id}) == summary
        async with database.session() as db:
            saved = await db.get(ExecutionRun, record.execution_id)
            assert saved.summary["counts"] == summary["counts"]

        checkpoint_reader = tools["list_execution_checkpoints"]
        page = await checkpoint_reader.ainvoke({"run_id": record.execution_id, "limit": 1})
        assert page["checkpoints"][0]["messages"][-1]["text"] == "Done"
        assert page["next_before_id"]
        older = await checkpoint_reader.ainvoke(
            {"run_id": record.execution_id, "before_id": page["next_before_id"], "limit": 1}
        )
        assert older["checkpoints"][0]["checkpoint_id"] != page["next_before_id"]

        await create_agent(
            _FakeModel(messages=iter([AIMessage(content="Different run")])),
            checkpointer=checkpointer,
        ).ainvoke(
            {"messages": [("user", "Different run")]},
            {"configurable": {"thread_id": thread}, "metadata": {AUDIT_RUN_METADATA_KEY: str(uuid4())}},
        )
        assert await checkpoint_reader.ainvoke({"run_id": record.execution_id, "limit": 1}) == page

        for use_fallback in (False, True):
            diagnostic_model = _FakeModel(messages=iter([
                AIMessage(content="", tool_calls=[
                    {"name": "list_execution_runs", "id": "runs", "args": {}},
                ]),
                AIMessage(content="", tool_calls=[
                    {"name": "get_execution_summary", "id": "summary", "args": {
                        "run_id": record.execution_id,
                    }},
                ]),
                AIMessage(content="", tool_calls=[
                    {"name": "list_execution_events", "id": "events", "args": {
                        "run_id": record.execution_id,
                    }},
                ]),
                AIMessage(content="Diagnosis based on the audited run."),
            ]))
            qa = create_agent(
                _DisconnectedModel(messages=iter(())) if use_fallback else diagnostic_model,
                tools=list(tools.values()),
                system_prompt=QA_AGENT_PROMPT,
                middleware=[FallbackMiddleware(
                    role="qa", agent="main", fallback=diagnostic_model,
                )] if use_fallback else [],
            )
            response = await qa.ainvoke({"messages": [("user", "分析下上一轮为什么报错")]})
            evidence = [message for message in response["messages"] if isinstance(message, ToolMessage)]
            assert [message.name for message in evidence] == [
                "list_execution_runs", "get_execution_summary", "list_execution_events",
            ]
            assert record.execution_id in evidence[0].content
        assert {
            "actor": "coder",
            "parent_call_id": "delegated-1",
            "kind": "model",
            "status": "success",
            "count": 2,
        } in summary["counts"]
        result = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.execution_id,
                "name": "task",
                "status": "success",
            }
        )
        item = result["events"][0]
        assert item["call_id"] == "delegated-1"
        assert item["parent_call_id"] is None
        children = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.execution_id,
                "parent_call_id": "delegated-1",
            }
        )
        assert any(
            child["name"] == "readPlanStep" and child["parent_call_id"] == "delegated-1"
            for child in children["events"]
        )
        payload = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.execution_id,
                "event_id": item["event_id"],
            }
        )
        assert payload["next_content_offset"] == 4_000
        tail = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.execution_id,
                "event_id": item["event_id"],
                "content_offset": 4_000,
            }
        )
        assert tail["next_content_offset"] is None
        content = json.loads(payload["content"] + tail["content"])
        assert content["output"] == "Coder result"
        assert marker not in content["input"]["description"]
        assert content["input"]["subagent_type"] == "coder"
        restricted = {
            item.name: item
            for item in build_execution_audit_tools(
                database,
                session_id=session_id,
                thread_id=str(uuid4()),
            )
        }
        assert "error" in await restricted["get_execution_summary"].ainvoke(
            {"run_id": record.execution_id}
        )
    finally:
        await database.dispose()
