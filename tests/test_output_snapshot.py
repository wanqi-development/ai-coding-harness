"""Snapshot/cursor consistency and Gateway recovery contracts."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from ai_coding_harness.api.routes import chat
from ai_coding_harness.server.run_store import RunCursorExpired, run_buffer_key
from ai_coding_harness.server.stream_run_buffer import RedisStreamRunBuffer
from tests.run_fakes import ScriptedService
from tests.test_chat_stream_route import _app, _Client
from tests.test_chat_stream_route import route_database as _route_database
from tests.test_stream_run_buffer import redis_namespace as _redis_namespace

redis_namespace = _redis_namespace
route_database = _route_database


async def test_snapshot_survives_trimming_and_only_replays_the_suffix(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")
    for i in range(2100):
        await output.append(key, {"type": "progress_text", "content": str(i) + ",", "run_id": "model"})
    snapshot = await output.snapshot(key)
    assert snapshot["last_seq"] == 2100
    assert len(snapshot["events"]) < 5
    assert "".join(event["content"] for event in snapshot["events"]) == "".join(str(i) + "," for i in range(2100))
    with pytest.raises(RunCursorExpired):
        await output.read(key, 0)
    await output.append(key, {"type": "progress_text", "content": "suffix", "run_id": "model"})
    assert await output.read(key, snapshot["last_seq"]) == [
        (2101, {"type": "progress_text", "content": "suffix", "run_id": "model"}),
    ]


async def test_snapshot_watermark_matches_content_during_concurrent_reads(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")

    async def publish():
        for _ in range(150):
            await output.append(key, {"type": "progress_text", "content": "x"})

    task = asyncio.create_task(publish())
    while not task.done():
        state = await output.snapshot(key)
        if state:
            assert len(state["events"][0]["content"]) == state["last_seq"]
    await task
    state = await output.snapshot(key)
    assert len(state["events"][0]["content"]) == state["last_seq"] == 150


async def test_snapshot_projects_latest_state_and_preserves_tool_boundaries(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")
    base = {"content": "before pause"}
    await output.seed_snapshot(key, base)
    await output.seed_snapshot(key, {"content": "must not overwrite"})
    trace = {"phase": "start", "node_kind": "tool", "run_id": "tool1", "content": "", "data": {"input": "read"}}
    frames = [
        {"type": "usage", "usage": {"calls": 1}},
        {"type": "todos", "items": [{"status": "pending"}]},
        {"type": "run", "run": trace},
        {"type": "reasoning", "content": "a", "agent": "coder"},
        {"type": "reasoning", "content": "b", "agent": "coder"},
        {"type": "run", "run": {**trace, "phase": "finish", "content": "ok"}},
        {"type": "todos", "items": [{"status": "completed"}]},
        {"type": "usage", "usage": {"calls": 2}},
        {"type": "done", "paused": True},
    ]
    for frame in frames:
        await output.append(key, frame)
    state = await output.snapshot(key)
    assert state["record"] == base and state["last_seq"] == len(frames)
    assert state["events"] == [frames[7], frames[6], frames[2], {**frames[3], "content": "ab"}, frames[5], frames[8]]
    ttl = await redis.ttl(output._key(key, "snapshot"))
    assert 0 < ttl <= 30
    await output.append(run_buffer_key("session", "other"), {"type": "ai", "content": "independent"})
    assert await output.snapshot(key) == state


async def test_legacy_stream_without_a_complete_projection_never_claims_a_cursor(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "old")
    await redis.xadd(output._key(key, "frames"), {"frame": json.dumps({"type": "ai", "content": "old"})}, id="5-0")
    await output.append(key, {"type": "progress_text", "content": "new"})
    assert await output.snapshot(key) is None


async def test_invalid_delivery_projection_stays_invalid_after_further_frames(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")
    for frame in [{"type": "ai", "content": "partial"}, {"type": "stream_reset"}, {"type": "done"}]:
        await output.append(key, frame)
    assert await output.snapshot(key) is None


async def snapshot_client(monkeypatch, frames):
    app = _app(ScriptedService(frames))
    first = _Client("POST", "/chat/s-1", body=b'{"message":"hi"}')
    await first.run(app)
    monkeypatch.setattr(chat, "assistant_record", AsyncMock(return_value=None))
    return app, first.execution_id


async def test_snapshot_route_returns_cursor_and_translates_approval(monkeypatch):
    approval = {"approval_id": "i", "kind": "git_approval", "logical_run_id": "r", "execution_id": "e",
                "command": "git reset", "request_hash": "hash", "created_at": "2026-12-24T00:00:00Z",
                "options": [], "status": "pending", "expires_at": "2026-12-25T00:00:00Z"}
    app, eid = await snapshot_client(monkeypatch, [
        {"type": "progress_text", "content": "prefix"},
        {"type": "approval", "approval": approval}, {"type": "done", "paused": True},
    ])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/chat/s-1/snapshot", params={"execution_id": eid})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    value = response.json()
    assert value["last_seq"] == 3 and value["execution_id"] == eid and value["done"]
    assert value["events"][1]["type"] == "interrupt"
    assert "approval" not in value["events"][1]


async def test_snapshot_route_checks_ownership_and_retryable_redis_errors(monkeypatch):
    app, eid = await snapshot_client(monkeypatch, [{"type": "done"}])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/chat/s-1/snapshot", params={"execution_id": "invalid"})).status_code == 400
        assert (await client.get("/chat/s-1/snapshot", params={"execution_id": "f" * 32})).status_code == 410
        app.state.runs.snapshot = AsyncMock(side_effect=RedisConnectionError("private server information"))
        response = await client.get("/chat/s-1/snapshot", params={"execution_id": eid})
    assert response.status_code == 503 and "private" not in response.text


async def test_stream_transient_error_does_not_claim_permanent_expiration():
    runs = SimpleNamespace()

    async def failing(*args, **kwargs):
        raise RedisConnectionError("offline")
        yield

    runs.subscribe = failing
    assert [event async for event in chat._stream(runs, "session", 10, "e")] == [
        {"event": "stream_unavailable", "data": "{}"},
    ]


async def test_terminal_execution_does_not_require_a_successfully_published_done(monkeypatch):
    app, eid = await snapshot_client(monkeypatch, [{"type": "done"}])
    async with app.state.database.session() as db:
        execution = await db.get(chat.ExecutionRun, eid)
        execution.status = "completed"
    app.state.runs.snapshot = AsyncMock(return_value={
        "record": None, "last_seq": 2100, "events": [{"type": "ai", "content": "delivered"}],
    })
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/chat/s-1/snapshot", params={"execution_id": eid})
        assert response.json()["done"] is True
        assert response.json()["last_seq"] == 2100
        assert response.json()["events"] == [{"type": "ai", "content": "delivered"}]
        app.state.runs.snapshot = AsyncMock(side_effect=RedisConnectionError("offline"))
        record = {"content": "durable", "extra": {"execution_id": eid, "output_snapshot_status": "final"}}
        monkeypatch.setattr(chat, "assistant_record", AsyncMock(return_value=record))
        response = await client.get("/chat/s-1/snapshot", params={"execution_id": eid})
        assert response.json()["done"] is True
        assert response.json()["last_seq"] is None
        assert response.json()["record"] == record


@pytest.mark.parametrize("status", ["running", "completed", "paused"])
async def test_durable_fallback_has_no_invented_cursor(route_database, status):
    from datetime import UTC, datetime
    from uuid import uuid4

    from ai_coding_harness.db.models import (
        AgentSession,
        ExecutionRun,
        SessionRecord,
        SessionRecordDetail,
    )
    from tests.session_cache_fake import StubSessionCache

    eid, rid, sid = uuid4().hex, uuid4().hex, str(uuid4())
    async with route_database.session() as db:
        session = AgentSession(public_id=sid)
        db.add(session)
        await db.flush()
        execution = ExecutionRun(id=eid, run_id=rid, session_id=session.id, thread_id=sid,
                                 execution_type="chat", status=status, created_at=datetime.now(UTC))
        record = SessionRecord(session_id=session.id, run_id=rid, type="assistant")
        db.add_all([execution, record])
        await db.flush()
        db.add(SessionRecordDetail(record_id=record.id, content="durable output", extra={
            "execution_id": eid, "output_snapshot_status": "paused" if status == "paused" else "final",
        }))
    app = _app(ScriptedService([]))
    app.state.database = route_database
    app.state.session_cache = StubSessionCache({sid: SimpleNamespace(
        public_id=sid, db_id=session.id, user_id=None, status="active",
    )})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/chat/{sid}/snapshot", params={"execution_id": eid})
    assert response.status_code == 200
    state = response.json()
    assert state["record"]["content"] == "durable output" and state["last_seq"] is None
    assert state["done"] == (status != "running")


@pytest.mark.parametrize("field", ["parent_run_id", "root_run_id", "agent", "name", "part"])
async def test_model_delta_projection_keeps_distinct_sources(redis_namespace, field):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")
    left = {"type": "run", "run": {
        "run_id": "m", "node_kind": "model", "phase": "delta", "content": "a",
        "parent_run_id": "p", "root_run_id": "r", "agent": "coder", "name": "model", "data": {"part": "text"},
    }}
    right = json.loads(json.dumps(left))
    right["run"]["content"] = "b"
    if field == "part":
        right["run"]["data"]["part"] = "reasoning"
    else:
        right["run"][field] = "different"
    await output.append(key, left)
    await output.append(key, right)
    assert (await output.snapshot(key))["events"] == [left, right]


async def test_projection_merges_only_model_text_and_keeps_todo_updates(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")
    delta = {"run_id": "m", "node_kind": "model", "phase": "delta", "content": "x", "data": {"part": "text"}}
    todo = {"run_id": "t", "node_kind": "todos", "phase": "delta", "content": "", "data": {"items": [{"status": "pending"}]}}
    frames = [
        {"type": "run", "run": delta}, {"type": "run", "run": delta},
        {"type": "run", "run": todo},
        {"type": "run", "run": {**todo, "data": {"items": [{"status": "completed"}]}}},
    ]
    for frame in frames:
        await output.append(key, frame)
    state = await output.snapshot(key)
    assert state["last_seq"] == 4
    assert state["events"] == [{"type": "run", "run": {**delta, "content": "xx"}}, *frames[2:]]

async def test_confirmed_todo_ids_survive_redis_projection_and_refresh(redis_namespace):
    from tests.test_todo_binding_stream import bind, child, collector, event, feed

    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "todo-execution")
    sink = collector()
    for frame in feed(sink, bind(), child()):
        await output.append(key, frame)
    for index in range(100):
        await output.append(key, {"type": "progress_text", "content": str(index)})
    items = list(reversed(sink.todo_checkpoint()["main"]))
    items[0]["content"] = "已改名"
    for frame in feed(sink, event("main", todos=items)):
        await output.append(key, frame)
    snapshot = await output.snapshot(key)
    latest = next(frame for frame in snapshot["events"] if frame["type"] == "todos")
    assert latest["items"] == sink.snapshot().record_parts("", ())[-1]["items"]
    assert latest["items"][0]["id"] == "t2"
    assert latest["items"][0]["children"][0]["id"] == "call-a.0"


async def test_replay_keeps_original_plan_record_and_each_changed_resource(redis_namespace):
    redis, prefix = redis_namespace
    output = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "execution")
    events = [
        {"type": "plan_changed", "plan_id": 2, "record_id": 8, "change_id": "first"},
        {"type": "plan_changed", "plan_id": 9, "change_id": "other"},
        {"type": "memory_changed", "repository_id": 2, "change_id": "publish"},
        {"type": "plan_changed", "plan_id": 2, "change_id": "progress"},
        {"type": "done", "paused": True},
    ]
    for event in events:
        await output.append(key, event)
    snapshot = await output.snapshot(key)
    assert snapshot["last_seq"] == len(events)
    assert snapshot["events"] == events
