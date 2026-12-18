"""``WorkerRunHub``：把一轮对话从 HTTP 请求的生命周期里剥出来。

守的就是这个 bug：``EventSourceResponse`` 收到 ``http.disconnect`` 时会取消整个 task
group，而运行原来直接挂在那个请求上 —— **浏览器一刷新，这一轮就被杀掉**，``_run_agent``
走不到收尾的落库，成果与 token 一起丢。这里钉住「订阅者弃流不影响运行」，以及重放、
游标、并发拒绝这几条。假件见 ``tests/run_fakes.py``。

末尾两节是「终止」：用户点按钮 → ``POST /sessions/{id}/cancel`` → ``WorkerRunHub.cancel``。
取消不是故障，所以流要干净收尾（不产 error 帧）、重按要幂等。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.api.routes import sessions as sessions_route
from ai_coding_harness.server.run_queue import ResumeJob
from ai_coding_harness.server.run_store import RunInProgress
from ai_coding_harness.server.worker_runs import RUN_ERROR_MESSAGE, WorkerRunHub
from tests.run_fakes import (
    BoomService,
    GatedService,
    ScriptedService,
    StubSession,
    build_test_run_hub,
    execute_test_chat,
    output_gateway_for,
    settle,
)
from tests.session_cache_fake import StubSessionCache


async def _drain(hub: WorkerRunHub, session_id: str, after: int = 0) -> list[tuple[int, dict]]:
    return [(seq, frame) async for seq, frame in output_gateway_for(hub).subscribe(session_id, after)]


class _FlakyLock:
    """续期失败、但**能不能重新拿回**由构造参数决定的运行权。

    模拟 2026-10-12 真机上那次：SSH 隧道抖了一下 → 续期失败 → 钥匙 TTL 到点消失 → 之后
    每次 `renew` 都失败（`renew` 只查+续，不会重建），而 `acquire`（SET NX）还能拿回来。
    """

    cross_process = True

    def __init__(self, *, reacquire: bool, held: bool = True) -> None:
        self._reacquire = reacquire
        self._held = held
        self.acquires = 0
        self.renews = 0

    async def acquire(self, session_id: str) -> bool:
        self.acquires += 1
        if self.acquires == 1:
            return True  # 第一次执行任务时：这一轮本来就持有它
        return self._reacquire

    async def renew(self, session_id: str) -> bool:
        self.renews += 1
        return False

    async def release(self, session_id: str) -> None:
        return None

    async def held(self, session_id: str) -> bool:
        return self._held


async def test_a_lapsed_lock_is_taken_back_and_the_run_keeps_going(caplog) -> None:
    """钥匙过期（Redis 抖动）时先**重新拿回**，这一轮继续跑。

    实测那次：从 20:43:50 起 `renew` 每 30 秒失败一次、一直失败到轮次结束 —— 那 95 分钟里
    这一轮是「无主」跑的，UI 的订阅还先收尾了（界面显示成跑完了）。
    """
    lock = _FlakyLock(reacquire=True)
    # 一帧都不放行：这一轮停在「跑到一半」，好让续期那一步真的发生
    hub = build_test_run_hub(
        GatedService([{"type": "ai", "content": "a"}]),
        lock=lock,
        renew_interval=0.01,
        poll_interval=0.01,
    )
    caplog.set_level("INFO", logger="ai_coding_harness.server.worker_runs")
    await execute_test_chat(hub, "s", StubSession(), "hi")

    await settle()
    await asyncio.sleep(0.05)

    assert lock.renews >= 1 and lock.acquires >= 1, "续期失败后必须尝试重新拿回"
    assert await hub.is_running("s") is True, "拿回来了就该继续跑"
    assert any("重新取回" in r.getMessage() for r in caplog.records)
    await hub.shutdown()


async def test_a_lock_stolen_by_another_worker_ends_this_run(caplog) -> None:
    """真被别人拿走时**干净收尾**：别在没有所有权的情况下继续写同一个会话。"""
    lock = _FlakyLock(reacquire=False)
    service = GatedService([{"type": "done"}])
    hub = build_test_run_hub(service, lock=lock, renew_interval=0.01, poll_interval=0.01)
    caplog.set_level("WARNING", logger="ai_coding_harness.server.worker_runs")
    await execute_test_chat(hub, "s", StubSession(), "hi")

    await asyncio.sleep(0.05)

    assert await hub.is_running("s") is False, "被抢走就不该再报在跑"
    assert any("已被别的 worker 持有" in r.getMessage() for r in caplog.records)
    await hub.shutdown()


async def test_a_lock_blip_does_not_close_a_live_local_subscription() -> None:
    """本进程正在跑的轮次：锁短暂消失不该让**订阅**收尾。

    收尾了界面就会显示成「跑完了」，而这一轮其实还在跑（真机上就是这么发生的）。
    """
    service = GatedService([{"type": "ai", "content": "a"}, {"type": "done"}])
    hub = build_test_run_hub(
        service,
        lock=_FlakyLock(reacquire=True, held=False),
        renew_interval=30.0,
        poll_interval=0.01,
    )
    await execute_test_chat(hub, "s", StubSession(), "hi")

    await service.advance(1)
    got: list[tuple[int, dict]] = []

    async def drain() -> None:
        got.extend(await _drain(hub, "s"))

    subscriber = asyncio.create_task(drain())
    await settle()

    assert subscriber.done() is False, "本地这一轮还在跑，订阅不该收尾"

    await service.advance(1)
    await subscriber

    assert _texts(got) == ["a", None]
    await hub.shutdown()


def _texts(got: list[tuple[int, dict]]) -> list[Any]:
    return [frame.get("content") for _, frame in got]


async def test_subscriber_gets_every_frame_numbered_from_one() -> None:
    hub = build_test_run_hub(ScriptedService([{"type": "ai", "content": "a"}, {"type": "done"}]))
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await hub.wait("s")
    got = await _drain(hub, "s")
    assert [seq for seq, _ in got] == [1, 2]
    assert _texts(got) == ["a", None]


async def test_after_cursor_skips_the_frames_already_seen() -> None:
    """重连时带上已收到的最后一个帧号，只补后面的。"""
    hub = build_test_run_hub(ScriptedService([{"type": "ai", "content": str(i)} for i in range(4)]))
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await settle()
    got = await _drain(hub, "s", after=2)
    assert [seq for seq, _ in got] == [3, 4]


async def test_a_subscriber_joining_mid_run_replays_then_follows_live() -> None:
    """中途接进来的（刷新后接回）：先补已有的，再跟着新帧走。"""
    svc = GatedService([{"type": "ai", "content": c} for c in "abc"])
    hub = build_test_run_hub(svc)
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await svc.advance(2)

    got: list[tuple[int, dict]] = []

    async def collect() -> None:
        async for seq, frame in output_gateway_for(hub).subscribe("s", 0):
            got.append((seq, frame))

    task = asyncio.create_task(collect())
    await settle()
    assert [seq for seq, _ in got] == [1, 2]

    await svc.advance(1)
    assert [seq for seq, _ in got] == [1, 2, 3]
    await task


async def test_abandoning_a_subscriber_does_not_kill_the_run() -> None:
    """本轮修的那个 bug 的回归测试。

    ``aclose()`` 就是浏览器刷新时 sse-starlette 对生成器做的事。这一轮必须照跑到尾 ——
    成果落库靠的是运行本身，不是那个订阅者。
    """
    svc = GatedService([{"type": "ai", "content": c} for c in "abcd"])
    hub = build_test_run_hub(svc)
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await svc.advance(1)

    stream = output_gateway_for(hub).subscribe("s", 0)
    assert await anext(stream) == (1, {"type": "ai", "content": "a"})
    await stream.aclose()

    await svc.advance(3)
    await settle()
    assert not await hub.is_running("s")
    assert _texts(await _drain(hub, "s")) == list("abcd")


async def test_a_second_round_on_the_same_session_is_rejected() -> None:
    svc = GatedService([{"type": "done"}, {"type": "done"}])
    hub = build_test_run_hub(svc)
    await execute_test_chat(hub, "s", StubSession(), "hi")
    with pytest.raises(RunInProgress):
        await execute_test_chat(hub, "s", StubSession(), "again")
    await svc.advance(2)
    await settle()


async def test_a_cursor_stays_on_its_run_after_the_next_run_starts() -> None:
    release = asyncio.Event()

    class Service(ScriptedService):
        async def chat(self, session, message, **extra):
            async for frame in super().chat(session, message, **extra):
                yield frame
            if message == "two":
                await release.wait()

    svc = Service([{"type": "ai", "content": text} for text in ("old-1", "old-2")])
    hub = build_test_run_hub(svc)
    first = await execute_test_chat(hub, "s", StubSession(), "one")
    await hub.wait("s")

    svc.frames = [{"type": "ai", "content": "new"}]
    second = await execute_test_chat(hub, "s", StubSession(), "two")
    try:
        await settle()
        assert first != second
        assert await output_gateway_for(hub).latest_run_id("s") == second
        assert await hub.is_running("s")
        assert [item async for item in output_gateway_for(hub).subscribe("s", after=1, run_id=first)] == [
            (2, {"type": "ai", "content": "old-2"}),
        ]
    finally:
        release.set()
    await hub.wait("s")
    assert _texts(await _drain(hub, "s")) == ["new"]


async def test_a_second_start_cannot_enter_during_approval_lookup() -> None:
    entered, resume = asyncio.Event(), asyncio.Event()

    class Service(ScriptedService):
        async def pending_interrupt(self, session):
            entered.set()
            await resume.wait()

    hub = build_test_run_hub(Service([{"type": "done"}]))
    first = asyncio.create_task(execute_test_chat(hub, "s", StubSession(), "first"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    try:
        with pytest.raises(RunInProgress):
            await execute_test_chat(hub, "s", StubSession(), "duplicate")
    finally:
        resume.set()
        await first
        await hub.wait("s")


async def test_cancel_before_pump_starts_keeps_run_owned_until_finalized() -> None:
    hub = build_test_run_hub(ScriptedService([{"type": "ai", "content": "must not execute"}]))
    first = await execute_test_chat(hub, "s", StubSession(), "first")
    assert await hub.cancel("s") is True
    assert await hub.cancel("s") is False
    with pytest.raises(RunInProgress):
        await execute_test_chat(hub, "s", StubSession(), "too soon")
    with pytest.raises(asyncio.CancelledError):
        await hub.wait("s")
    assert [frame async for _, frame in output_gateway_for(hub).subscribe("s", run_id=first)] == [
        {"type": "done", "cancelled": True},
    ]
    assert await execute_test_chat(hub, "s", StubSession(), "after cleanup") != first
    await hub.wait("s")


async def test_a_crash_inside_the_service_surfaces_a_fixed_message() -> None:
    """service 在它自己接不住的地方炸了：帧里只给固定措辞，原始异常只进日志。"""
    hub = build_test_run_hub(BoomService())
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await hub.wait("s")
    got = await _drain(hub, "s")
    assert got[0] == (1, {"type": "ai", "content": "开头"})
    assert got[1] == (2, {"type": "error", "error": RUN_ERROR_MESSAGE})
    assert "工具输出" not in str(got)


async def test_subscribing_to_an_idle_session_ends_at_once() -> None:
    hub = build_test_run_hub(ScriptedService([]))
    assert await _drain(hub, "nope") == []


async def test_cancel_stops_the_run_but_retains_published_frames() -> None:
    svc = GatedService([{"type": "ai", "content": "published"}, {"type": "done"}])
    hub = build_test_run_hub(svc)
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await svc.advance(1)
    assert await hub.is_running("s")

    await hub.cancel("s")
    await settle()
    assert not await hub.is_running("s")
    assert [frame for _, frame in await _drain(hub, "s")] == [
        {"type": "ai", "content": "published"},
        {"type": "done", "cancelled": True},
    ]


async def test_cancel_reports_whether_a_round_was_really_running() -> None:
    """路由拿这个布尔值回 ``{"cancelled": ...}``：重按一次、或者刚好跑完了，都不是错误。"""
    svc = GatedService([{"type": "done"}, {"type": "done"}])
    hub = build_test_run_hub(svc)
    assert await hub.cancel("s") is False  # 这个会话从没跑过

    await execute_test_chat(hub, "s", StubSession(), "hi")
    await svc.advance(1)
    assert await hub.cancel("s") is True
    await settle()
    assert await hub.cancel("s") is False  # 已经停了，再按无效


async def test_cancel_on_a_finished_round_is_not_an_error() -> None:
    """用户点慢了、这一轮刚好自己跑完：task 已结束，如实回 false。"""
    hub = build_test_run_hub(ScriptedService([{"type": "done"}]))
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await settle()
    assert not await hub.is_running("s")
    assert await hub.cancel("s") is False


async def test_cancel_ends_an_attached_stream_without_an_error_frame() -> None:
    """「终止」后挂着的那条流要干净地收尾。

    取消不是故障：``CancelledError`` 是 ``BaseException``，pump 的 ``except Exception``
    接不住它，但 ``finally`` 照跑 —— 订阅者据此醒来、看到 ``done`` 就返回。所以这里不仅
    要「流结束了」，还要**没有** error 帧（有的话前端就会在正文后面接一行「错误」）。
    """
    svc = GatedService([{"type": "ai", "content": c} for c in "abc"])
    hub = build_test_run_hub(svc)
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await svc.advance(1)

    got: list[tuple[int, dict]] = []

    async def collect() -> None:
        async for seq, frame in output_gateway_for(hub).subscribe("s", 0):
            got.append((seq, frame))

    task = asyncio.create_task(collect())
    await settle()
    assert [seq for seq, _ in got] == [1]

    assert await hub.cancel("s") is True
    await asyncio.wait_for(task, timeout=5)
    assert _texts(got) == ["a", None]
    assert got[-1][1] == {"type": "done", "cancelled": True}
    assert RUN_ERROR_MESSAGE not in str(got)


async def test_shutdown_cancels_the_in_flight_runs() -> None:
    """退出前必须收干净：不然它们会在连接池拆掉之后还去写库。"""
    svc = GatedService([{"type": "ai", "content": "published"}, {"type": "done"}])
    hub = build_test_run_hub(svc)
    await execute_test_chat(hub, "s", StubSession(), "hi")
    await svc.advance(1)
    assert await hub.is_running("s")

    await asyncio.wait_for(hub.shutdown(), timeout=5)
    assert not await hub.is_running("s")
    assert await _drain(hub, "s") == [
        (1, {"type": "ai", "content": "published"}),
        (2, {"type": "done", "cancelled": True}),
    ]
    assert len(svc.recovery_calls) == 1, "优雅重启前必须保存工作区"


# -- 路由：POST /sessions/{id}/cancel ---------------------------------------


def _cancel_app(service: Any) -> FastAPI:
    """只装会话路由的最小应用 —— cancel 只碰 ``app.state.runs``，不查库、不建工作区。"""
    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.runs = build_test_run_hub(service)
    app.state.session_cache = StubSessionCache({"s": SimpleNamespace()})
    return app


async def test_the_cancel_route_reports_whether_it_stopped_a_round() -> None:
    """前端 ``cancelChat`` 读的就是这个 ``cancelled`` 键：键名或形状变了它就静默失灵。"""
    svc = GatedService([{"type": "done"}, {"type": "done"}])
    app = _cancel_app(svc)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        assert (await client.post("/sessions/s/cancel")).json() == {"cancelled": False}

        await execute_test_chat(app.state.runs, "s", StubSession(), "hi")
        await svc.advance(1)
        assert (await client.post("/sessions/s/cancel")).json() == {"cancelled": True}
        assert (await client.post("/sessions/s/cancel")).json() == {"cancelled": False}


async def test_persistent_redis_write_failure_does_not_stop_or_replay_tool(tmp_path):
    from uuid import uuid4

    from sqlalchemy import select

    from ai_coding_harness.db import dao
    from ai_coding_harness.db.models import SessionRecord, SessionRecordDetail, User
    from ai_coding_harness.server.run_store import RunOutputUnavailable
    from ai_coding_harness.server.service import HarnessService
    from tests.memory_run_store import MemoryRunBuffer
    from tests.postgres_database import PostgresTestDatabase, postgres_url
    from tests.test_plan_events import FAKE_SETTINGS, _FakeManager
    from tests.v3_events import text, tool_finish, tool_start

    writing = asyncio.Event()
    fail_write = asyncio.Event()
    write_failed = asyncio.Event()
    saved_final = asyncio.Event()
    tool_calls = 0

    class FaultyBuffer(MemoryRunBuffer):
        async def append(self, key, frame):
            writing.set()
            await fail_write.wait()
            write_failed.set()
            raise RunOutputUnavailable(key)

    checkpoint_saved = asyncio.Event()

    class Agent:
        async def astream_events(self, *args, **kwargs):
            return self.stream()

        async def stream(self):
            nonlocal tool_calls
            yield tool_start("test")
            await writing.wait()
            tool_calls += 1
            yield tool_finish()
            yield text("partial reply")
            await checkpoint_saved.wait()
            await write_failed.wait()
            yield text(" complete")

    class Manager(_FakeManager):
        def get_agent(self, *args):
            return Agent()

    settings = FAKE_SETTINGS.model_copy(update={
        "database_url": postgres_url(),
        "run_output_checkpoint_interval_seconds": 0.01,
    })
    database = PostgresTestDatabase(settings)
    await database.prepare()
    harness = HarnessService(settings=settings, manager=Manager([]), database=database)
    records = harness._records
    save_snapshot = records.save_output_snapshot
    snapshot_ids = {}

    async def observe_snapshot(session, run_id, content, extra, *, status):
        row_id = await save_snapshot(session, run_id, content, extra, status=status)
        if status == "partial" and content == "partial reply" and row_id is not None:
            snapshot_ids["partial"] = row_id
            checkpoint_saved.set()
        if status == "final":
            snapshot_ids["final"] = row_id
        return row_id

    records.save_output_snapshot = observe_snapshot

    class Service:
        is_output_interrupted = harness.is_output_interrupted

        async def chat(self, session, message):
            runtime = SimpleNamespace(sandbox=None, backend=None, agents={})
            async for frame in harness._executor.execute(
                TurnContext(session, runtime, TurnRequest(message=message)), "coding", (),
                agent=harness._manager.get_agent(runtime, session, None),
                graph_input={"messages": [{"role": "user", "content": message}]},
            ):
                yield frame
            saved_final.set()
            yield {"type": "done"}

    async with database.session() as db:
        db.add(User(id=1, username="owner"))
        await db.flush()
        row = await dao.create_session(db, public_id=uuid4(), user_id=1)
        session = SimpleNamespace(public_id=str(row.public_id), db_id=row.id)
    hub = build_test_run_hub(Service(), buffer=FaultyBuffer())
    try:
        run_id = await execute_test_chat(hub, session.public_id, session, "request")
        await asyncio.wait_for(checkpoint_saved.wait(), 5)
        assert not saved_final.is_set()
        fail_write.set()
        await asyncio.wait_for(saved_final.wait(), 5)
        await asyncio.wait_for(hub.wait(session.public_id), 5)
        assert await hub.is_output_interrupted(session, run_id)
        assert tool_calls == 1
        assert snapshot_ids["partial"] == snapshot_ids["final"]
        async with database.session() as db:
            record = (await db.scalars(select(SessionRecord).where(SessionRecord.type == "assistant"))).one()
            logical_run_id = record.run_id
        await save_snapshot(session, logical_run_id, "stale", {}, status="partial")
        async with database.session() as db:
            detail = await db.get(SessionRecordDetail, record.id)
            assert logical_run_id != run_id
            assert detail.extra["execution_id"] == run_id
            assert detail.content == "partial reply complete"
            assert detail.extra["output_snapshot_status"] == "final"
    finally:
        fail_write.set()
        await hub.shutdown()
        await database.dispose()


async def test_resume_updates_the_original_assistant_record():
    from uuid import uuid4

    from sqlalchemy import select

    from ai_coding_harness.config import Settings
    from ai_coding_harness.core.interrupts import InterruptKind
    from ai_coding_harness.db.dao import interrupts
    from ai_coding_harness.db.models import AgentSession, SessionRecord, SessionRecordDetail
    from ai_coding_harness.server.output_run_context import (
        current_execution_id,
        current_logical_run,
    )
    from ai_coding_harness.server.turn.records import TurnRecords
    from tests.memory_run_store import MemoryRunBuffer, MemoryRunLock
    from tests.postgres_database import PostgresTestDatabase, postgres_url

    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    records = TurnRecords(database=database)
    partial_ids = []

    class Service:
        is_output_interrupted = records.is_output_interrupted

        async def chat(self, session, message):
            from datetime import UTC, datetime, timedelta

            run_id = current_logical_run.get()
            async with database.session() as db:
                row = await interrupts.create_or_get_interrupt(
                    db, session_id=session.db_id, run_id=run_id, execution_id=current_execution_id.get(),
                    kind=InterruptKind.GIT_APPROVAL, thread_id=session.public_id, request_hash="git",
                    payload={}, expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
                await interrupts.bind_checkpoint(
                    db, session_id=session.db_id, interrupt_id=row.id, graph_interrupt_id="graph-id",
                    continuation={},
                )
            partial_ids.append(await records.save_output_snapshot(
                session, run_id, "before pause", {}, status="paused",
            ))
            yield {"type": "done", "paused": True}

        async def resume_interrupt(self, session, interrupt_id, decision):
            assert (interrupt_id, decision) == ("approval-1", "allow")
            partial_ids.append(await records.record(
                session, type="assistant", summary="continued", content="before pause and after resume",
            ))
            yield {"type": "done"}

    hub = WorkerRunHub(Service(), buffer=MemoryRunBuffer(), lock=MemoryRunLock())
    try:
        async with database.session() as db:
            row = AgentSession(public_id=uuid4())
            db.add(row)
            await db.flush()
            session = SimpleNamespace(db_id=row.id, public_id=str(row.public_id))
        first = await execute_test_chat(hub, session.public_id, session, "request")
        await hub.wait(session.public_id)
        assert await hub.is_output_interrupted(session, first)
        async with database.session() as db:
            original = (await db.scalars(select(SessionRecord))).one()
        execution_id = await hub.execute_job(session, ResumeJob(
            session_id=session.public_id, run_id=original.run_id, execution_id=uuid4().hex,
            interrupt_id="approval-1", decision="allow",
        ))
        await hub.wait(session.public_id)
        assert first != execution_id and original.run_id not in (first, execution_id)
        assert partial_ids == [original.id, original.id]
        assert await hub.is_output_interrupted(session, execution_id)
        assert await hub.is_output_interrupted(session, first)
        async with database.session() as db:
            row = (await db.scalars(select(SessionRecord))).one()
            detail = await db.get(SessionRecordDetail, row.id)
            assert detail.content == "before pause and after resume"
            assert detail.extra["execution_id"] == execution_id
        assert [frame async for _, frame in output_gateway_for(hub).subscribe(session.public_id, run_id=first)] == [
            {"type": "done", "paused": True},
        ]
    finally:
        await hub.shutdown()
        await database.dispose()
