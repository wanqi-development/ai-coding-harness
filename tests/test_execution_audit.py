"""Integration checks for native task delegation and QA evidence access."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from deepagents.backends.state import StateBackend
from deepagents.middleware.subagents import SubAgentMiddleware
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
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
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.db import AgentSession
from ai_coding_harness.db.models import ExecutionEvent, ExecutionRun
from ai_coding_harness.observability.execution_audit import (
    AUDIT_RUN_METADATA_KEY,
    ExecutionRecorder,
)
from ai_coding_harness.observability.tool_audit_policy import tool_evidence
from ai_coding_harness.tools.execution_audit import build_execution_audit_tools
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.session_factory import single_repo_session
from tests.turn_context import turn_context


class _FakeModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class _DisconnectedModel(_FakeModel):
    async def _agenerate(self, *args, **kwargs):
        raise ConnectionError("primary unavailable")


async def test_repeat_guard_records_blocked_arguments_before_tool_body():
    audit = Mock(terms=(), start_tool=AsyncMock(side_effect=[1, 2, 3]), finish_tool=AsyncMock())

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
        ],
    )
    with pytest.raises(TurnStop):
        await agent.ainvoke(
            {"messages": [("user", "Check the plan")]},
            context=context,
        )
    decisions = [
        call.kwargs for call in audit.record.call_args_list if call.kwargs["kind"] == "decision"
    ]
    assert executed == [(77, "workflow")]
    assert [item["detail"]["count"] for item in decisions] == [2, 3]
    assert all(item["detail"]["input"] == args for item in decisions)
    assert decisions[-1]["detail"]["interrupted"] is True
    assert [item.args[0] for item in audit.finish_tool.await_args_list] == [1, 2, 3]
    assert audit.finish_tool.await_args_list[-1].kwargs["status"] == "blocked"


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

    result = ToolMessage(content="failure\n[Command failed with exit code 7]", tool_call_id="run")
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
        record = ExecutionRecorder(
            database,
            session=single_repo_session(
                thread, session_id, RepoSpec(platform=Platform.GITHUB, owner="owner", repo="project"),
            ),
            intent="coding",
            terms=(marker,),
            task_id=None,
        )
        await record.start()
        checkpointer = InMemorySaver()

        running_event_ids = {}

        @tool
        async def readPlanStep(plan_id: int, step_id: str) -> str:
            """Read one step from a confirmed plan."""
            async with database.session() as db:
                running = await db.scalars(
                    select(ExecutionEvent).where(
                        ExecutionEvent.run_id == record.run_id,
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
                    "metadata": {AUDIT_RUN_METADATA_KEY: record.run_id},
                }, context=context,
            )
        finally:
            await record.finish("completed", {}, task_id=8)

        async with database.session() as db:
            run = await db.get(ExecutionRun, record.run_id)
            assert (run.session_id, run.thread_id, run.project) == (session_id, thread, "owner/project")
            finished = await db.scalars(
                select(ExecutionEvent).where(
                    ExecutionEvent.run_id == record.run_id,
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
        summary = await tools["get_execution_summary"].ainvoke({"run_id": record.run_id})
        assert summary["summary_status"] == "ready"
        async with database.session() as db:
            saved = await db.get(ExecutionRun, record.run_id)
            assert saved.summary["counts"] == summary["counts"]
            saved.summary = None
        assert await tools["get_execution_summary"].ainvoke({"run_id": record.run_id}) == summary
        async with database.session() as db:
            saved = await db.get(ExecutionRun, record.run_id)
            assert saved.summary["counts"] == summary["counts"]

        checkpoint_reader = tools["list_execution_checkpoints"]
        page = await checkpoint_reader.ainvoke({"run_id": record.run_id, "limit": 1})
        assert page["checkpoints"][0]["messages"][-1]["text"] == "Done"
        assert page["next_before_id"]
        older = await checkpoint_reader.ainvoke(
            {"run_id": record.run_id, "before_id": page["next_before_id"], "limit": 1}
        )
        assert older["checkpoints"][0]["checkpoint_id"] != page["next_before_id"]

        await create_agent(
            _FakeModel(messages=iter([AIMessage(content="Different run")])),
            checkpointer=checkpointer,
        ).ainvoke(
            {"messages": [("user", "Different run")]},
            {"configurable": {"thread_id": thread}, "metadata": {AUDIT_RUN_METADATA_KEY: str(uuid4())}},
        )
        assert await checkpoint_reader.ainvoke({"run_id": record.run_id, "limit": 1}) == page

        for use_fallback in (False, True):
            diagnostic_model = _FakeModel(messages=iter([
                AIMessage(content="", tool_calls=[
                    {"name": "list_execution_runs", "id": "runs", "args": {}},
                ]),
                AIMessage(content="", tool_calls=[
                    {"name": "get_execution_summary", "id": "summary", "args": {
                        "run_id": record.run_id,
                    }},
                ]),
                AIMessage(content="", tool_calls=[
                    {"name": "list_execution_events", "id": "events", "args": {
                        "run_id": record.run_id,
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
            assert record.run_id in evidence[0].content
        assert {
            "actor": "coder",
            "parent_call_id": "delegated-1",
            "kind": "model",
            "status": "success",
            "count": 2,
        } in summary["counts"]
        result = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.run_id,
                "name": "task",
                "status": "success",
            }
        )
        item = result["events"][0]
        assert item["call_id"] == "delegated-1"
        assert item["parent_call_id"] is None
        children = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.run_id,
                "parent_call_id": "delegated-1",
            }
        )
        assert any(
            child["name"] == "readPlanStep" and child["parent_call_id"] == "delegated-1"
            for child in children["events"]
        )
        payload = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.run_id,
                "event_id": item["event_id"],
            }
        )
        assert payload["next_content_offset"] == 4_000
        tail = await tools["list_execution_events"].ainvoke(
            {
                "run_id": record.run_id,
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
            {"run_id": record.run_id}
        )
    finally:
        await database.dispose()
