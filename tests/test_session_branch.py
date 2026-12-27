from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import AgentSession, SessionArchive, User
from ai_coding_harness.server.session_archive import seal_session, unfinished_session_tasks
from ai_coding_harness.server.session_branch import (
    create_context_branch,
    inherited_checkpoint_messages,
    inherited_model_messages,
    live_conversation,
)
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.mark.asyncio
async def test_branch_prefix_and_archive_without_a_successor(tmp_path):
    database = PostgresTestDatabase(Settings(
        _env_file=None, database_url=postgres_url(),
    ))
    await database.prepare()
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            source = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=source.id, platform="gitee", owner="team", name="backend", url="https://gitee.com/team/backend",
            )
            await add_binding(
                db, session_id=source.id, platform="gitee", owner="team", name="frontend",
                url="https://gitee.com/team/frontend",
            )
            for role, content in (("user", "question"), ("assistant", "answer"), ("user", "later")):
                record = await dao.add_record(
                    db, session_id=source.id, type=role, content=content,
                    extra={"completed_checkpoint_id": "reply-checkpoint"} if role == "assistant" else None,
                )
                if role == "assistant":
                    cutoff = record.id
            rows = await live_conversation(db, source.id, cutoff)
            assert source.workspace_id is not None and source.workspace_id != source.public_id
            child = await create_context_branch(db, source, rows, cutoff)
            assert await inherited_model_messages(db, child.id) == [
                {"role": "user", "content": "question"}, {"role": "assistant", "content": "answer"},
            ]
            assert (child.parent_session_id, child.fork_record_id, child.fork_checkpoint_id) == (
                source.id, cutoff, "reply-checkpoint",
            )
            from ai_coding_harness.session.context import Session
            original = Session.from_row(source)
            branched = Session.from_row(child)
            source_binding = (await list_bindings(db, source.id))[0]
            child_binding = (await list_bindings(db, child.id))[0]
            task = await dao.create_work_task(
                db, session=original, session_repo_id=source_binding.id, title="source", requirement_summary="task",
            )
            assert [item.id for item in await unfinished_session_tasks(db, session_id=source.id, user_id=1)] == [task.id]
            assert await unfinished_session_tasks(db, session_id=child.id, user_id=1) == []
            assert not await dao.list_repository_tasks(db, session=branched, session_repo_id=child_binding.id)
            assert await dao.get_task_by_id(db, session=branched, task_id=task.id) is None
            # A valid foreign key to a different session must not confer task access.
            task.repositories[0].session_repo_id = child_binding.id
            await db.flush()
            assert await dao.get_task_by_id(db, session=original, task_id=task.id) is None
            assert await dao.get_task_by_id(db, session=branched, task_id=task.id) is None
            assert await unfinished_session_tasks(db, session_id=source.id, user_id=1) == []
            assert child.workspace_id is not None and child.workspace_id != source.workspace_id
            assert child.sandbox_id is None
            assert [item.name for item in await list_bindings(db, child.id)] == ["backend", "frontend"]
            await seal_session(db, session_id=source.id, key="archive", sha256="x", size=1, count=3)
            assert (await db.get(SessionArchive, source.id)).successor_session_id is None
            assert len((await db.scalars(select(AgentSession.id))).all()) == 2
            assert source.status == "archived"
        saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=SimpleNamespace(checkpoint={
            "channel_values": {"messages": [
                HumanMessage(content="checkpoint question"),
                AIMessage(content="", tool_calls=[{"name": "edit", "args": {}, "id": "call"}]),
                ToolMessage(content="private tool state", tool_call_id="call"),
                AIMessage(content="checkpoint answer"),
            ]},
        })))
        assert await inherited_checkpoint_messages(
            database, SimpleNamespace(_checkpointer=saver), child.id,
        ) == [
            {"role": "user", "content": "checkpoint question"},
            {"role": "assistant", "content": "checkpoint answer"},
        ]
        saver.aget_tuple.assert_awaited_once_with({"configurable": {
            "thread_id": str(source.public_id), "checkpoint_ns": "",
            "checkpoint_id": "reply-checkpoint",
        }})
    finally:
        await database.dispose()


async def test_archive_handoff_persists_plan_and_workspace():
    from ai_coding_harness.db.models import Plan, PlanCheckout, PlanRepository, PlanStep
    from ai_coding_harness.server.workspace_handoff import transfer_workspace
    from ai_coding_harness.session.context import Session

    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            source = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=source.id, platform="github", owner="team", name="api",
                url="https://github.com/team/api",
            )
            original, = await list_bindings(db, source.id)
            plan = Plan(session_id=source.id, content="delivery", status="executing")
            db.add(plan)
            await db.flush()
            scope = {"plan_id": plan.id, "session_repo_id": original.id}
            db.add_all([
                PlanRepository(**scope, position=1),
                PlanCheckout(**scope, base_ref="main", base_commit="a" * 40),
                PlanStep(**scope, step_id="A", position=1, goal="implement", depends_on=[],
                         write_scope=["api.py"], done_criteria=["tested"]),
            ])
            task = await dao.create_work_task(
                db, session=Session.from_row(source), title="task", requirement_summary="work",
                branch="feature/task", **scope,
            )
            await dao.append_task_submission(
                db, session=Session.from_row(source), task_id=task.id, **scope, branch="feature/task",
                base_ref="main", commit_sha="b" * 40, head_sha="", summary="change",
            )
            await dao.add_record(db, session_id=source.id, type="assistant", content="progress",
                                 extra={"completed_checkpoint_id": "cp"})
            rows = await live_conversation(db, source.id, None)
            entry = await seal_session(db, session_id=source.id, key="archive", sha256="x", size=1, count=1)
            child = await transfer_workspace(db, source, entry, rows, [task])
            assert child.workspace_id == source.workspace_id
            assert child.fork_checkpoint_id == "cp" and child.parent_session_id == source.id
            assert entry.successor_session_id == child.id
            child_id, task_id, plan_id = child.id, task.id, plan.id
        async with database.session() as db:
            binding, = await list_bindings(db, child_id)
            assert binding.id != original.id and binding.repository_id == original.repository_id
            resumed, = await unfinished_session_tasks(db, session_id=child_id, user_id=1)
            assert (resumed.id, resumed.repositories[0].session_repo_id, resumed.repositories[0].branch) == (task_id, binding.id, "feature/task")
            receipt, = await dao.submissions_for(db, task_id)
            assert (receipt.session_repo_id, receipt.commit_sha) == (binding.id, "b" * 40)
            assert (await db.get(Plan, plan_id)).session_id == child_id
            for model in (PlanRepository, PlanCheckout, PlanStep):
                assert await db.scalar(select(model.session_repo_id).where(model.plan_id == plan_id)) == binding.id
    finally:
        await database.dispose()
