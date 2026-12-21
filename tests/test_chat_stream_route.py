"""chat 路由的接口层契约：帧号、409、以及**客户端断开不杀本轮**。

不走 ``httpx.ASGITransport``（它会把响应读完才返回，模拟不了「读到一半断开」），而是自己
造 scope / receive / send 直驱 ASGI —— 断开时机要精确可控，那正是浏览器刷新时发生的事。
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ai_coding_harness.api.routes import chat as chat_route
from ai_coding_harness.api.routes import interrupts
from ai_coding_harness.config import Settings
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.output_run_context import current_execution_id, current_logical_run
from tests.memory_run_store import MemoryRunBuffer, MemoryRunLock
from tests.run_fakes import GatedService, ScriptedService, build_test_run_hub, settle
from tests.session_cache_fake import StubSessionCache


def _app(service: Any) -> FastAPI:
    """Gateway 经队列交给独立的测试 Worker，两端共享输出缓冲区。"""
    app = FastAPI()
    app.include_router(chat_route.router)
    app.state.settings = Settings(_env_file=None)
    owner = SimpleNamespace(public_id="s-1", db_id=1, repo=None, user_id=None, status="active")
    app.state.session_cache = StubSessionCache({"s-1": owner})
    buffer, lock = MemoryRunBuffer(), MemoryRunLock()
    worker = build_test_run_hub(service, buffer=buffer, lock=lock)
    app.state.worker = worker
    app.state.service = SimpleNamespace(
        pending_interrupt=getattr(service, "pending_interrupt", AsyncMock(return_value=None)),
    )

    async def publish(job):
        session = app.state.session_cache.sessions[job.session_id]
        await worker.execute_job(session, job)
        return True

    queue = SimpleNamespace(publish=publish, has_job=worker.is_running)
    app.state.runs = GatewayRunHub(queue=queue, buffer=buffer, lock=lock)

    # 仅在事务退出后让投递方看见新记录。数据库集成用例会替换此夹具。
    records = {}

    @asynccontextmanager
    async def database_session():
        staged = []

        async def scalar(statement):
            column = statement.column_descriptions[0]
            if column.get("entity") is None:
                return True  # 会话锁
            return next((row.id for row in records.values() if row.status == "queuing"), None)

        async def get(model, key, *, with_for_update=None):
            return owner if model is AgentSession else records.get(key)

        yield SimpleNamespace(scalar=scalar, scalars=AsyncMock(return_value=[]), get=get, add=staged.append)
        records.update((row.id, row) for row in staged)

    app.state.database = SimpleNamespace(session=database_session)
    return app


class _Client:
    """驱动一次 ASGI 请求。

    ``disconnect`` 决定请求体送到之后 ``receive`` 的走向：等着（正常收流）还是甩一句
    ``http.disconnect``（浏览器刷新）。
    """

    def __init__(self, method: str, path: str, query: str = "", body: bytes = b"",
                 disconnect: bool = False) -> None:
        headers = [(b"host", b"test")]
        if body:
            headers += [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ]
        self.scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": query.encode(),
            "root_path": "", "headers": headers,
            "server": ("test", 80), "client": ("test", 1),
        }
        self._body = body
        self._delivered = False
        self._disconnect = disconnect
        self.sent: list[dict] = []

    async def _receive(self) -> dict:
        if not self._delivered:
            self._delivered = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        if self._disconnect:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()  # 客户端一直挂着，不发消息
        raise AssertionError("unreachable")

    async def _send(self, message: dict) -> None:
        self.sent.append(message)

    async def run(self, app: FastAPI, timeout: float = 5.0) -> None:
        await asyncio.wait_for(app(self.scope, self._receive, self._send), timeout=timeout)

    @property
    def status(self) -> int:
        return next(m["status"] for m in self.sent if m["type"] == "http.response.start")

    @property
    def execution_id(self) -> str:
        headers = next(m["headers"] for m in self.sent if m["type"] == "http.response.start")
        return dict(headers)[b"x-execution-id"].decode()

    @property
    def events(self) -> list[dict[str, Any]]:
        """SSE 响应拆成事件；注释（ping）与无 data 的块直接跳过。"""
        body = b"".join(
            m.get("body", b"") for m in self.sent if m["type"] == "http.response.body"
        )
        out: list[dict[str, Any]] = []
        for block in re.split(rb"\r?\n\r?\n", body):
            eid: str | None = None
            name = "message"
            data: list[str] = []
            for line in re.split(rb"\r?\n", block):
                if line.startswith(b"id: "):
                    eid = line[4:].decode()
                elif line.startswith(b"event: "):
                    name = line[7:].decode()
                elif line.startswith(b"data: "):
                    data.append(line[6:].decode())
            if data:
                out.append({"id": eid, "event": name, "data": json.loads("\n".join(data))})
        return out


async def test_post_streams_numbered_frames() -> None:
    app = _app(ScriptedService([{"type": "ai", "content": "a"}, {"type": "done"}]))
    client = _Client("POST", "/chat/s-1", body=b'{"message":"hi"}')
    await client.run(app)
    assert client.status == 200
    assert re.fullmatch(r"[0-9a-f]{32}", client.execution_id)
    assert dict(client.sent[0]["headers"])[b"x-run-id"].decode() != client.execution_id
    async with app.state.database.session() as db:
        row = await db.get(ExecutionRun, client.execution_id)
        assert row.run_id == dict(client.sent[0]["headers"])[b"x-run-id"].decode()
        assert (row.status, row.job_payload) == ("queued", None)
    assert [e["id"] for e in client.events] == ["1", "2"]
    assert [e["data"]["type"] for e in client.events] == ["ai", "done"]


async def test_post_forwards_multi_step_answers() -> None:
    svc = ScriptedService([{"type": "done"}])
    app = _app(svc)
    body = json.dumps(
        {
            "message": "",
            "clarification_id": "clr-1",
            "answers": [
                {"step_id": "intent", "choice": 0},
                {"step_id": "refund", "choice": 1},
            ],
        }
    ).encode()
    client = _Client("POST", "/chat/s-1", body=body)
    await client.run(app)

    assert svc.calls == [
        {
            "message": "",
            "clarification_id": "clr-1",
            "answers": [
                {"step_id": "intent", "choice": 0},
                {"step_id": "refund", "choice": 1},
            ],
        }
    ]


@pytest.mark.parametrize("answers", [
    [{"step_id": "intent", "choice": 0, "other": "synthetic-private-value"}],
    [{"step_id": "intent", "choice": "synthetic-private-value"}],
    [{"step_id": "intent", "other": "synthetic-private-value" * 100}],
    [{"step_id": "intent", "other": "   "}],
    [{"step_id": "intent", "choice": -1}],
    [{"step_id": "intent"}],
    [{"step_id": "intent", "choice": 0}, {"step_id": "intent", "other": "synthetic-private-value"}],
])
async def test_invalid_chat_answers_do_not_echo_input(answers):
    service = ScriptedService([])
    app = _app(service)
    client = _Client("POST", "/chat/s-1", body=json.dumps({
        "message": "synthetic-private-value",
        "clarification_id": "clr-1",
        "answers": answers,
    }).encode())
    await client.run(app)

    assert client.status == 422
    body = b"".join(frame.get("body", b"") for frame in client.sent)
    assert json.loads(body) == {"detail": "聊天请求格式无效，请检查消息和澄清回答。"}
    assert service.calls == []


async def test_error_frames_also_carry_an_id() -> None:
    app = _app(ScriptedService([{"type": "error", "error": "炸了"}]))
    client = _Client("POST", "/chat/s-1", body=b'{"message":"hi"}')
    await client.run(app)
    assert client.events == [{"id": "1", "event": "error", "data": {"error": "炸了"}}]


async def test_a_client_disconnect_does_not_kill_the_round() -> None:
    """本轮修的 bug：刷新断开的只是订阅，这一轮必须跑完（成果落库靠它，不是那个连接）。"""
    svc = GatedService([{"type": "ai", "content": c} for c in "abc"])
    app = _app(svc)
    client = _Client("POST", "/chat/s-1", body=b'{"message":"hi"}', disconnect=True)
    await client.run(app)

    assert await app.state.runs.is_running("s-1")
    await svc.advance(1)
    resumed = _Client("GET", "/chat/s-1/stream", query=f"execution_id={client.execution_id}&after=0")
    reconnect = asyncio.create_task(resumed.run(app))
    await settle()
    assert not reconnect.done(), "正在运行的 B 轮要接上继续等剩余帧"
    await svc.advance(2)
    await reconnect
    assert not await app.state.runs.is_running("s-1")
    assert resumed.execution_id == client.execution_id
    assert dict(resumed.sent[0]["headers"])[b"x-run-id"] == dict(client.sent[0]["headers"])[b"x-run-id"]
    assert [event["id"] for event in resumed.events] == ["1", "2", "3"]


async def test_get_stream_replays_from_the_cursor() -> None:
    svc = ScriptedService([{"type": "ai", "content": str(i)} for i in range(3)])
    app = _app(svc)
    initial = _Client("POST", "/chat/s-1", body=b'{"message":"hi"}')
    await initial.run(app)
    execution_id = initial.execution_id

    missing_id = _Client("GET", "/chat/s-1/stream", query="after=2")
    await missing_id.run(app)
    assert missing_id.status == 409

    client = _Client("GET", "/chat/s-1/stream", query=f"execution_id={execution_id}&after=2")
    await client.run(app)
    assert [(e["id"], e["data"]["content"]) for e in client.events] == [("3", "2")]


async def test_get_stream_on_an_idle_session_ends_at_once() -> None:
    app = _app(ScriptedService([]))
    client = _Client("GET", "/chat/s-1/stream")
    await client.run(app)
    assert client.status == 200
    assert client.events == []


async def test_a_second_post_while_running_is_rejected_with_409() -> None:
    """前端刷新后绕过禁用态再发一条：后端必须硬拒，否则两轮会踩同一个 thread_id。"""
    svc = GatedService([{"type": "done"}, {"type": "done"}])
    app = _app(svc)
    initial = _Client("POST", "/chat/s-1", body=b'{"message":"hi"}', disconnect=True)
    await initial.run(app)
    assert initial.status == 200

    client = _Client("POST", "/chat/s-1", body=b'{"message":"again"}')
    await client.run(app)
    assert client.status == 409
    await svc.advance(2)


@pytest.fixture
async def route_database():
    from tests.postgres_database import PostgresTestDatabase, postgres_url

    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    try:
        yield database
    finally:
        await database.dispose()


@pytest.mark.parametrize("status", ["archived", "destroyed"])
async def test_chat_rechecks_session_after_unlocked_redis_lookup(route_database, status):
    from uuid import uuid4

    from sqlalchemy import select

    async with route_database.session() as db:
        row = AgentSession(public_id=uuid4())
        db.add(row)
        await db.flush()
    sid = str(row.public_id)
    app = _app(ScriptedService([]))
    app.state.database = route_database
    app.state.session_cache = StubSessionCache({
        sid: SimpleNamespace(public_id=sid, db_id=row.id, user_id=None, repo=None),
    })

    async def change_session(session_id):
        # A competing Gateway must be able to acquire the same lock during Redis I/O.
        async with chat_route.session_mutation(SimpleNamespace(app=app), session_id) as db:
            (await db.get(AgentSession, row.id)).status = status
        return False

    app.state.runs.has_pending_work = change_session
    client = _Client("POST", f"/chat/{sid}", body=b'{"message":"hello"}')
    await client.run(app)
    assert client.status == 409
    async with route_database.session() as db:
        assert (await db.get(AgentSession, row.id)).status == status
        assert await db.scalar(select(ExecutionRun.id)) is None


@pytest.mark.parametrize(("kind", "choice"), [
    ("git_approval", "allow"), ("plan_delete", "deny"), ("skill_publish", "allow:coder"),
    ("command_environment", "deny"),
])
@pytest.mark.parametrize("queued", [False, True])
async def test_interrupt_routes_resume_same_turn_on_new_stream(kind, choice, route_database, queued, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from ai_coding_harness.core.interrupts import InterruptKind
    from ai_coding_harness.db.dao import interrupts as dao
    from ai_coding_harness.server.interrupts import service

    database = route_database
    async with database.session() as db:
        owner = AgentSession(public_id=uuid4())
        db.add(owner)
        await db.flush()
    sid = str(owner.public_id)
    session = SimpleNamespace(public_id=sid, db_id=owner.id, user_id=1, repo=None)
    class Service:
        async def pending_interrupt(self, session):
            async with database.session() as db:
                row = await service.pending_request(db, session_id=session.db_id)
                return service.public_payload(row) if row else None

        async def chat(self, session, message):
            async with database.session() as db:
                row = await dao.create_or_get_interrupt(
                    db, session_id=session.db_id, run_id=current_logical_run.get(),
                    execution_id=current_execution_id.get(),
                    kind=InterruptKind.PLAN_CLOSE if kind == "plan_delete" else InterruptKind(kind),
                    thread_id=sid, request_hash="hash",
                    payload={"command": "test", "action": "", "risk": "", "details": {"_user_id": 1},
                             "options": [{"id": "allow", "label": "继续"}, {"id": "deny", "label": "拒绝"}]},
                    expires_at=datetime.now(UTC) + timedelta(hours=24),
                )
                await dao.bind_checkpoint(db, session_id=session.db_id, interrupt_id=row.id,
                                          graph_interrupt_id="graph-pause", continuation={})
            self.interrupt_id = row.id
            yield {"type": "approval", "approval": service.public_payload(row)}
            yield {"type": "done", "paused": True}

        async def resume_interrupt(self, session, interrupt_id, decision):
            assert (interrupt_id, decision) == (self.interrupt_id, choice)
            async with database.session() as db:
                row = await service.get_request(db, session_id=owner.id, interrupt_id=interrupt_id, lock=True)
                await service.begin_resume(db, row=row, choice=decision)
                await service.finish_request(db, row=row)
            yield {"type": "ai", "content": current_logical_run.get()}
            yield {"type": "done"}

    app = _app(Service())
    monkeypatch.setattr(interrupts, "current_user_id", lambda request: 1)
    app.state.database = database
    app.state.session_cache = StubSessionCache({sid: session})
    app.include_router(interrupts.router)
    initial = _Client("POST", f"/chat/{sid}", body=b'{"message":"hi"}')
    await initial.run(app)
    event = initial.events[0]["data"]
    assert event["type"] == "interrupt"
    info = event["interrupt"]
    assert info["execution_id"] == initial.execution_id
    assert info["run_id"] == dict(initial.sent[0]["headers"])[b"x-run-id"].decode()
    root = f"/sessions/{sid}/interrupts"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(root + "/pending")).json() == info
        assert (await client.post(root + "/other/resume", json={"choice": choice})).status_code == 404
        resume_url = root + "/" + info["interrupt_id"] + "/resume"
        assert (await client.post(resume_url, json={"choice": "invalid"})).status_code == 422
        original_publish = app.state.runs.publish_job
        if queued:
            from redis.exceptions import ConnectionError as RedisConnectionError
            monkeypatch.setattr(app.state.runs, "publish_job", AsyncMock(side_effect=RedisConnectionError("offline")))
        response = await client.post(resume_url, json={"choice": choice})
        assert response.status_code == (202 if queued else 200)
        result = response.json()
        if queued:
            pending = (await client.get(root + "/pending")).json()
            assert pending["resume_execution_id"] == result["execution_id"]
            repeat = await client.post(resume_url, json={"choice": choice})
            assert repeat.status_code == 202 and repeat.json() == result
            waiting = await client.get(f"/chat/{sid}/stream", params={"execution_id": result["execution_id"]})
            assert waiting.status_code == 425
            from ai_coding_harness.server import job_delivery
            monkeypatch.setattr(app.state.runs, "publish_job", original_publish)
            assert await job_delivery.deliver(database, app.state.runs, result["execution_id"])
        assert result["run_id"] == info["run_id"]
        assert result["execution_id"] != initial.execution_id
        path = f"/chat/{sid}/stream"
        stream = _Client("GET", path, query="execution_id=" + result["execution_id"])
        await stream.run(app)
        assert stream.execution_id == result["execution_id"]
        assert dict(stream.sent[0]["headers"])[b"x-run-id"].decode() == info["run_id"]
        assert stream.events[0]["data"]["content"] == info["run_id"]
        assert (await client.get(root + "/pending")).json() is None
        repeated = await client.post(resume_url, json={"choice": choice})
        assert repeated.status_code == 200 and repeated.json() == result
        assert (await client.get(path, params={"run_id": info["run_id"]})).status_code == 400
        assert (await client.get(path, params={"execution_id": info["run_id"]})).status_code == 410
    await app.state.worker.shutdown()


async def test_reopen_during_resume_uses_same_logical_run_for_history_and_subscription(route_database):
    from uuid import uuid4

    from ai_coding_harness.api.routes import sessions
    from ai_coding_harness.server import job_delivery
    from ai_coding_harness.server.turn.records import TurnRecords

    app = _app(ScriptedService([]))
    app.include_router(sessions.router)
    app.state.database = route_database
    run_id, execution_id = uuid4().hex, uuid4().hex
    async with route_database.session() as db:
        owner = AgentSession(public_id=uuid4())
        db.add(owner)
        await db.flush()
        sid = str(owner.public_id)
        job_delivery.stage(
            db, session_id=owner.id, thread_id=sid, execution_id=execution_id,
            run_id=run_id, execution_type="resume", payload={},
        )
    session = SimpleNamespace(public_id=sid, db_id=owner.id, user_id=None, repo=None)
    app.state.session_cache = StubSessionCache({sid: session})
    records = TurnRecords(database=route_database)
    token = current_execution_id.set(uuid4().hex)
    try:
        with pytest.raises(RuntimeError, match="logical run ID"):
            await records.record(session, type="assistant", content="no logical run")
        record_id = await records.save_output_snapshot(session, run_id, "paused", {}, status="paused")
    finally:
        current_execution_id.reset(token)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        detail = (await client.get(f"/sessions/{sid}")).json()
        assert detail["running"] and (detail["run_id"], detail["execution_id"]) == (run_id, execution_id)
        item, = (await client.get(f"/sessions/{sid}/records")).json()["items"]
        assert (item["id"], item["run_id"]) == (record_id, run_id)
        assert item["extra"]["execution_id"] != execution_id
        path = f"/sessions/{sid}/records"
        assert (await client.get(path, params={"run_id": run_id})).json()["items"] == [item]
        assert (await client.get(path, params={"run_id": execution_id})).json()["items"] == []


async def test_queued_resume_stream_waits_even_when_redis_is_offline():
    from redis.exceptions import ConnectionError as RedisConnectionError

    app = _app(ScriptedService([]))
    app.state.session_cache.sessions["s-1"].db_id = 1
    execution_id = "a" * 32
    queued = SimpleNamespace(session_id=1, status="queuing")
    @asynccontextmanager
    async def database_session():
        yield SimpleNamespace(get=AsyncMock(return_value=queued))
    app.state.database = SimpleNamespace(session=database_session)
    app.state.runs.has_run = AsyncMock(side_effect=RedisConnectionError("offline"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/chat/s-1/stream", params={"execution_id": execution_id})
        assert response.status_code == 425
        assert response.headers["retry-after"] == "2"


async def test_chat_delivery_survives_redis_failure_and_gateway_restart(route_database):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from redis.exceptions import ConnectionError as RedisConnectionError

    from ai_coding_harness.server import job_delivery
    from ai_coding_harness.server.run_queue import ChatJob, RedisRunQueue
    from tests.test_distributed_runs import _Redis

    class UnreliableRedis(_Redis):
        failure = "offline"

        async def eval(self, *args):
            if self.failure == "offline":
                raise RedisConnectionError("offline")
            result = await super().eval(*args)
            if self.failure == "lost reply":
                raise RedisConnectionError("lost reply")
            return result

    database = route_database
    async with database.session() as db:
        owner = AgentSession(public_id=uuid4())
        db.add(owner)
        await db.flush()
    sid = str(owner.public_id)
    redis = UnreliableRedis()
    queue = RedisRunQueue(redis, prefix="test:")
    buffer = MemoryRunBuffer()
    service = SimpleNamespace()
    app = _app(service)
    app.state.database = database
    app.state.settings = Settings(_env_file=None)
    repo_secret = "synthetic-repository-secret"
    token = "sk-" + "TestOnly" * 4
    app.state.session_cache = StubSessionCache({
        sid: SimpleNamespace(
            public_id=sid, db_id=owner.id, user_id=None, repo=SimpleNamespace(token=repo_secret),
        ),
    })
    app.state.runs = GatewayRunHub(queue=queue, buffer=buffer, lock=MemoryRunLock())

    client = _Client("POST", f"/chat/{sid}", body=json.dumps({
        "message": f"hello {repo_secret} {token}",
        "clarification_id": "clr-1",
        "answers": [
            {"step_id": "intent", "choice": 0},
            {"step_id": "scope", "other": f"  scope {token}  "},
            {"step_id": "details", "other": f"details {repo_secret}"},
        ],
    }).encode(), disconnect=True)
    await client.run(app)
    assert client.status == 200
    execution_id = client.execution_id
    expected_message = "hello [REDACTED_CREDENTIAL] [REDACTED_CREDENTIAL]"
    expected_answers = [
        {"step_id": "intent", "choice": 0},
        {"step_id": "scope", "other": "scope [REDACTED_CREDENTIAL]"},
        {"step_id": "details", "other": "details [REDACTED_CREDENTIAL]"},
    ]
    duplicate = _Client("POST", f"/chat/{sid}", body=b'{"message":"duplicate"}', disconnect=True)
    await duplicate.run(app)
    assert duplicate.status == 409
    async with database.session() as db:
        row = await db.get(ExecutionRun, execution_id)
        assert (row.status, row.delivery_attempts) == ("queuing", 1)
        assert row.job_payload["message"] == expected_message
        assert row.job_payload["answers"] == expected_answers
        row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)

    app.state.runs = GatewayRunHub(queue=queue, buffer=buffer, lock=MemoryRunLock())
    redis.failure = "lost reply"
    await job_delivery.retry_due(database, app.state.runs)
    redis.failure = None
    assert await job_delivery.deliver(database, app.state.runs, execution_id)
    job = await queue.claim(consumer="worker")
    assert isinstance(job, ChatJob) and job.execution_id == execution_id
    assert job.message == expected_message
    assert job.answers == expected_answers
    assert job.clarification_id == "clr-1"
    assert not redis.stream
    async with database.session() as db:
        row = await db.get(ExecutionRun, execution_id)
        assert (row.status, row.delivery_attempts, row.job_payload) == ("queued", 2, None)


async def test_obsolete_interrupt_http_routes_are_removed():
    from ai_coding_harness.api.routes import command_environment, sessions

    app = _app(ScriptedService([]))
    app.include_router(sessions.router)
    app.include_router(command_environment.router)
    app.include_router(interrupts.router)
    paths = app.openapi()["paths"]
    assert "/sessions/{session_id}/interrupts/pending" in paths
    assert "/sessions/{session_id}/interrupts/{interrupt_id}/resume" in paths
    assert not any("git-approval" in path or "environment-requests" in path for path in paths)
