"""Intent context uses a configurable number of complete rounds."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai_coding_harness.agent.turn_context import TurnAccounting, TurnRequest
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Base, dao
from ai_coding_harness.db.models import (
    AgentSession,
    SessionRecord,
    SessionRecordDetail,
)
from ai_coding_harness.server.intent import _user_prompt
from ai_coding_harness.server.turn.intent import TurnIntent
from tests.postgres_database import postgres_url


@asynccontextmanager
async def _database(tmp_path: Path):
    engine = create_async_engine(postgres_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    class _Db:
        @asynccontextmanager
        async def session(self):
            async with factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

    db = _Db()
    async with db.session() as session:
        row = AgentSession(public_id=uuid.uuid4())
        session.add(row)
        await session.flush()
        session_id = row.id
    try:
        yield db, session_id
    finally:
        await engine.dispose()


async def _add(
    db,
    session_id: int,
    kind: str,
    content: str,
    *,
    extra: dict | None = None,
    summary: str | None = None,
) -> None:
    async with db.session() as session:
        record = SessionRecord(
            session_id=session_id,
            type=kind,
            summary=summary or content[:200],
        )
        session.add(record)
        await session.flush()
        session.add(
            SessionRecordDetail(
                record_id=record.id,
                content=content,
                extra=extra or {},
            )
        )


@pytest.mark.asyncio
async def test_recent_dialogue_skips_interrupted_round_limit_and_keeps_them(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, session_id):
        await _add(db, session_id, "user", "窗口外的旧问题")
        await _add(db, session_id, "assistant", "窗口外的旧回答")

        await _add(db, session_id, "user", "第一轮：提交 PR")
        await _add(db, session_id, "assistant", "第一轮完整回答")
        await _add(db, session_id, "user", "第二轮：执行到一半")
        await _add(
            db,
            session_id,
            "assistant",
            "第二轮中断前的内容",
            extra={"partial": True, "cancelled": True},
        )
        await _add(db, session_id, "user", "第三轮")
        await _add(db, session_id, "assistant", "第三轮完整回答")
        await _add(
            db,
            session_id,
            "plan",
            "第三轮关联方案",
            extra={},
            summary="第三轮方案标题",
        )
        await _add(db, session_id, "user", "第四轮")
        await _add(db, session_id, "assistant", "第四轮完整回答")
        await _add(db, session_id, "user", "第五轮：又中断")
        await _add(
            db,
            session_id,
            "assistant",
            "第五轮中断前内容",
            extra={"partial": True},
        )

        async with db.session() as session:
            rows = await dao.recent_dialogue(
                session,
                session_id=session_id,
                rounds=3,
            )

    content = [text for _role, text in rows]
    assert "窗口外的旧问题" not in content
    assert "第一轮：提交 PR" in content
    assert "第二轮中断前的内容" in content
    assert "第五轮中断前内容" in content
    assert all("第三轮关联方案" not in text for text in content)
    assert any(role == "plan" and text.startswith("方案 #") for role, text in rows)
    assert [role for role, _text in rows].count("assistant_interrupted") == 2


@pytest.mark.asyncio
async def test_default_intent_context_includes_the_sixth_complete_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("INTENT_HISTORY_TURNS", raising=False)
    async with _database(tmp_path) as (db, session_id):
        for index in range(1, 8):
            await _add(db, session_id, "user", f"问题 {index}")
            reply = "方案 #10 执行到第 2 步时中断" if index == 2 else f"回答 {index}"
            await _add(db, session_id, "assistant", reply)

        intent = TurnIntent(settings=Settings(_env_file=None), database=db)
        context = await intent.load_context(SimpleNamespace(db_id=session_id))

    assert intent._settings.intent_history_turns == 6
    prompt = _user_prompt("按之前说的从第 2 步继续", dialogue=context.dialogue)
    assert "[用户] 问题 1" not in prompt
    assert "[助手] 方案 #10 执行到第 2 步时中断" in prompt
    assert "[助手] 回答 7" in prompt
    assert "本轮消息：按之前说的从第 2 步继续" in prompt


async def test_retry_uses_only_last_safe_progress_for_classification(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, session_id):
        goal = "windows现在是正常的，PR也已经合并了"
        await _add(db, session_id, "user", goal)
        await _add(db, session_id, "assistant", "异常正文", extra={
            "intent": "qa", "partial": True,
            "error": {"type": "GraphRecursionError", "message": "异常详情"},
            "parts": [
                {"kind": "progress_text", "content": "早期进度"},
                {"kind": "progress_text", "content": "核对 PR #3 并登记验收 example-private " + "补" * 410},
                {"kind": "tool", "content": "工具正文"},
            ],
        })
        service = TurnIntent(settings=Settings(_env_file=None, intent_llm_enabled=False), database=db)
        context = await service.load_context(SimpleNamespace(db_id=session_id), terms=("example-private",))
    classify = AsyncMock()
    monkeypatch.setattr("ai_coding_harness.server.turn.intent.detect_intent", classify)
    await service.detect("重试", context, accounting=TurnAccounting())
    kwargs = classify.await_args.kwargs
    assert kwargs["previous_intent"] == "qa"
    assert context.dialogue == [{"role": "user", "content": goal}]
    assert len(context.failed_progress) == 400
    prompt = _user_prompt("重试", dialogue=kwargs["dialogue"])
    assert goal in prompt and "核对 PR #3 并登记验收" in prompt
    assert "GraphRecursionError" in prompt and "不代表完成或授权" in prompt
    for hidden in ("example-private", "异常正文", "异常详情", "工具正文", "早期进度"):
        assert hidden not in prompt


async def test_turn_context_shares_session_and_recovers_after_one_failed_query(monkeypatch):
    events: list[str] = []

    async def rollback():
        events.append("rollback")

    connection = SimpleNamespace(rollback=rollback)

    @asynccontextmanager
    async def session():
        events.append("open")
        yield connection
        events.append("close")

    def query(name, result):
        async def select(db, *, session_id, **kwargs):
            assert db is connection and session_id == 1
            events.append(name)
            if isinstance(result, Exception):
                raise result
            return result

        return select

    monkeypatch.setattr(dao, "recent_user_summaries", query("history", ["问题"]))
    monkeypatch.setattr(dao, "latest_assistant_tail", query("reply", RuntimeError("query failed")))
    monkeypatch.setattr(dao, "latest_assistant_intent", query("intent", RuntimeError("query failed")))
    monkeypatch.setattr(dao, "recent_dialogue", query("dialogue", [("user", "问题")]))
    service = TurnIntent(
        settings=SimpleNamespace(intent_history_turns=6),
        database=SimpleNamespace(session=session),
    )

    context = await service.load_context(SimpleNamespace(db_id=1))
    assert context == TurnRequest(
        dialogue=[{"role": "user", "content": "问题"}],
    )
    assert events == ["open", "intent", "rollback", "dialogue", "close"]

    service._settings.intent_history_turns = 0
    events.clear()
    assert await service.load_context(SimpleNamespace(db_id=1)) == TurnRequest()
    assert not events
