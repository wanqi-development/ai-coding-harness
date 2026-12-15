from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import AgentSession, SessionArchive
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
            source = await dao.create_session(db, public_id=uuid4(), user_id=1)
            repo = await dao.create_repository(
                db, session_id=source.id, owner="team", name="backend", url="https://gitee.com/team/backend",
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
            child = await create_context_branch(db, source, repo, rows, cutoff)
            assert await inherited_model_messages(db, child.id) == [
                {"role": "user", "content": "question"}, {"role": "assistant", "content": "answer"},
            ]
            assert (child.parent_session_id, child.fork_record_id, child.fork_checkpoint_id) == (
                source.id, cutoff, "reply-checkpoint",
            )
            from ai_coding_harness.session.context import Session
            original = Session.from_rows(source, repo)
            branched = Session.from_rows(child, repo)
            source_binding = (await list_bindings(db, source.id))[0]
            child_binding = (await list_bindings(db, child.id))[0]
            task = await dao.create_work_task(
                db, session=original, session_repo_id=source_binding.id, title="source", requirement_summary="task",
            )
            assert [item.id for item in await unfinished_session_tasks(db, session_id=source.id, user_id=1)] == [task.id]
            assert await unfinished_session_tasks(db, session_id=child.id, user_id=1) == []
            assert not await dao.list_repository_tasks(db, session=branched, session_repo_id=child_binding.id)
            assert await dao.get_task_by_id(db, session=branched, task_id=task.id) is None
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
