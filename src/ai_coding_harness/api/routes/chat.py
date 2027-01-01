"""Chat route — SSE streaming; 业务逻辑在 server 层。

Worker 执行任务，HTTP 订阅 Gateway 的输出：断开连接时任务可以继续执行。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sse_starlette.sse import EventSourceResponse

from ai_coding_harness.api.routes.command_environment import CredentialInputRoute
from ai_coding_harness.api.schemas import ChatRequest, InterruptInfo
from ai_coding_harness.api.session_guard import session_mutation
from ai_coding_harness.api.session_lookup import resolve_session
from ai_coding_harness.db.dao.execution_runs import ACTIVE, ExecutionStatus
from ai_coding_harness.db.models import ExecutionRun
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.chat_submission import build_chat_payload
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.output_snapshot import assistant_record
from ai_coding_harness.server.run_store import RunCursorExpired, RunInProgress


class ChatInputRoute(CredentialInputRoute):
    validation_error_detail = "聊天请求格式无效，请检查消息和澄清回答。"


router = APIRouter(prefix="/chat", tags=["chat"], route_class=ChatInputRoute)


def _sse(seq: int, event: dict[str, Any]) -> dict[str, str]:
    """一帧 → 一条 SSE 消息。

    ``id`` 是帧号，客户端拿它当续传游标（重连时回传 ``after``）。让服务端编号而不是让
    客户端自己数：某帧 JSON 解析失败被跳过时，本地计数会错位、重连后重复渲染一段。
    """
    if event.get("type") == "stream_reset":
        return {"event": "stream_expired", "data": "{}"}
    if event.get("type") == "approval" and event.get("approval"):
        info = InterruptInfo.from_pending(event["approval"])
        event = {"type": "interrupt", "interrupt": info.model_dump(mode="json")}
    if event.get("type") == "error":
        return {
            "id": str(seq),
            "event": "error",
            "data": json.dumps({"error": event.get("error")}, ensure_ascii=False),
        }
    return {"id": str(seq), "data": json.dumps(event, ensure_ascii=False)}


async def _stream(
    runs: GatewayRunHub, session_id: str, after: int, execution_id: str | None
) -> AsyncIterator[dict[str, str]]:
    try:
        kwargs = {"run_id": execution_id} if execution_id else {}
        async for seq, event in runs.subscribe(session_id, after, **kwargs):
            yield _sse(seq, event)
            if event.get("type") == "stream_reset":
                return
    except RunCursorExpired:
        yield {"event": "stream_expired", "data": "{}"}
    except (RedisConnectionError, RedisTimeoutError):
        yield {"event": "stream_unavailable", "data": "{}"}


async def _wait_for_delivery(database, runs, session_id: str, execution_id: str):
    while True:
        async with database.session() as db:
            execution = await db.get(ExecutionRun, execution_id)
        if execution is None or execution.status != ExecutionStatus.QUEUING:
            try:
                async for event in _stream(runs, session_id, 0, execution_id):
                    yield event
                return
            except (RedisConnectionError, RedisTimeoutError):
                yield {"event": "stream_unavailable", "data": "{}"}
                return
        await asyncio.sleep(0.5)


@router.post("/{session_id}")
async def chat(
    session_id: str, req: ChatRequest, request: Request
) -> EventSourceResponse:
    """向会话发送消息，SSE 流式返回。

    此处解析会话描述并在落库前脱敏；工作区由 Worker 按需准备。

    本轮已在跑时返回 409 —— 运行不再挂在请求上，同一个会话并发两轮会互相踩
    （同一个 thread_id、同一个工作区）。
    """
    state = request.app.state
    runs: GatewayRunHub = state.runs
    session = await resolve_session(request, session_id)
    session_id = session.public_id
    payload = build_chat_payload(req, session, state.settings)
    run_id = uuid4().hex
    execution_id = uuid4().hex
    try:
        # Redis 暂时不可用时仍可持久化请求，等待后台重试。
        with suppress(RedisConnectionError, RedisTimeoutError):
            if await runs.has_pending_work(session_id):
                raise RunInProgress(session_id)
        async with session_mutation(request, session_id, active_id=session.db_id) as db:
            # 当前会话已经有一条正在执行的消息，即还未入队的消息或者还在中断中时，说明本轮已在执行中
            # 这里也是判断ExecutionRun的状态， Running 或 Queuing 或 Queued 都会返回 True
            if (await job_delivery.has_active_execution(db, session.db_id)
                    or await interrupts.pending_request(db, session_id=session.db_id)):
                raise RunInProgress(session_id)
            job_delivery.stage(
                db, execution_id=execution_id, session_id=session.db_id, thread_id=session_id,
                run_id=run_id, execution_type="chat", payload=payload,
            )
    except RunInProgress:
        raise HTTPException(
            status_code=409, detail="本轮仍在进行中，等它结束或刷新页面接回。"
        ) from None
    # 等会话事务提交后再投递，确保 Worker 能读取执行记录。
    queued = await job_delivery.deliver(state.database, runs, execution_id)
    return EventSourceResponse(
        _stream(runs, session_id, 0, execution_id)
        if queued else _wait_for_delivery(state.database, runs, session_id, execution_id),
        headers={"X-Run-ID": run_id, "X-Execution-ID": execution_id},
    )


@router.get("/{session_id}/snapshot")
async def output_snapshot(
    session_id: str, request: Request, execution_id: str, response: Response,
) -> dict[str, Any]:
    """Return a coherent display snapshot and its exclusive SSE replay cursor."""
    response.headers["Cache-Control"] = "no-store"
    session = await resolve_session(request, session_id, allow_admin_read=True)
    if not re.fullmatch(r"[0-9a-f]{32}", execution_id):
        raise HTTPException(400, "invalid execution_id")
    state = request.app.state
    async with state.database.session() as db:
        execution = await db.get(ExecutionRun, execution_id)
    if execution is None or execution.session_id != session.db_id:
        raise HTTPException(410, "输出流已过期，请重新加载聊天记录")
    terminal = execution.status not in ACTIVE
    try:
        snapshot = await state.runs.snapshot(session.public_id, execution_id)
        stream_exists = snapshot is None and await state.runs.has_run(session.public_id, execution_id)
    except RedisError:
        if not terminal:
            raise HTTPException(503, "输出快照暂不可用，请稍后重试") from None
        snapshot, stream_exists = None, False
    if snapshot is None or terminal:
        record = await assistant_record(state.database, session.db_id, execution.run_id)
        extra = record.get("extra", {}) if record else {}
        # A terminal physical execution must never expose a later resumed run's output.
        same_execution = extra.get("execution_id") == execution_id
        if terminal and same_execution and extra.get("output_snapshot_status") in {"final", "paused"}:
            snapshot = {"record": record, "events": [], "last_seq": None}
        elif snapshot is None:
            snapshot = {
                "record": record if same_execution or not terminal else None, "events": [],
                "last_seq": None if stream_exists or terminal or same_execution else 0,
            }
    events = snapshot["events"]
    # The worker commits the terminal status after draining its output queue.
    # A lost final done frame must not send the client into a resubscribe loop.
    done = terminal
    converted = []
    for event in events:
        if event.get("type") == "done":
            done = True
        # Match the live SSE approval conversion, including credential filtering.
        converted.append(
            {"type": "error", "error": event.get("error")}
            if event.get("type") == "error" else json.loads(_sse(0, event)["data"])
        )
    return {
        **snapshot, "events": converted, "run_id": execution.run_id,
        "execution_id": execution_id, "status": execution.status, "done": done,
    }


@router.get("/{session_id}/stream")
async def stream(
    session_id: str, request: Request, after: int = 0, execution_id: str | None = None
) -> EventSourceResponse:
    """只订阅、不启动：刷新或断线后带着游标接回本轮正在跑的流。

    本轮已结束（缓冲还在）也能用 —— 拿到的是完整重放，前端据此把这一轮补全。
    """
    session = await resolve_session(request, session_id, allow_admin_read=True)
    runs: GatewayRunHub = request.app.state.runs
    if "run_id" in request.query_params or after < 0:
        raise HTTPException(status_code=400, detail="请使用 execution_id 和非负游标")
    if execution_id is None:
        if after > 0:
            raise HTTPException(status_code=409, detail="续读需要提供原轮次 execution_id")
        latest = getattr(runs, "latest_run_id", None)
        execution_id = await latest(session.public_id) if latest is not None else None
    elif not re.fullmatch(r"[0-9a-f]{32}", execution_id):
        raise HTTPException(status_code=400, detail="invalid execution_id")
    headers = None
    if execution_id is not None:
        async with request.app.state.database.session() as db:
            execution = await db.get(ExecutionRun, execution_id)
        if execution is None or execution.session_id != session.db_id:
            raise HTTPException(status_code=410, detail="输出流已过期，请重新加载聊天记录")
        if execution.status == ExecutionStatus.QUEUING:
            raise HTTPException(425, "请求已保存，等待投递", headers={"Retry-After": "2"})
        if execution.status not in ACTIVE:
            try:
                available = await runs.has_run(session.public_id, execution_id)
            except (RedisConnectionError, RedisTimeoutError):
                raise HTTPException(503, "输出流暂不可用，请稍后重试") from None
            if not available:
                raise HTTPException(status_code=410, detail="输出流已过期，请重新加载聊天记录")
        headers = {"X-Run-ID": execution.run_id, "X-Execution-ID": execution_id}
    return EventSourceResponse(
        _stream(runs, session.public_id, after, execution_id),
        headers=headers,
    )
