"""Chat route — SSE streaming; 业务逻辑在 server 层。

运行本身在 ``RunAccess`` 里，HTTP 只是订阅者：请求断了断的是订阅，不是这一轮。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sse_starlette.sse import EventSourceResponse

from ai_coding_harness.api.schemas import ChatRequest, InterruptInfo
from ai_coding_harness.api.session_guard import session_mutation
from ai_coding_harness.api.session_lookup import resolve_session
from ai_coding_harness.db.dao.execution_runs import ACTIVE, ExecutionStatus
from ai_coding_harness.db.models import ExecutionRun
from ai_coding_harness.safety.credential_pii import (
    credential_detector,
    credential_terms,
    redact_credentials,
)
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.distributed_runs import DistributedRunHub
from ai_coding_harness.server.run_store import RunCursorExpired
from ai_coding_harness.server.runs import RunAccess, RunInProgress

router = APIRouter(prefix="/chat", tags=["chat"])


def _sse(seq: int, event: dict[str, Any]) -> dict[str, str]:
    """一帧 → 一条 SSE 消息。

    ``id`` 是帧号，客户端拿它当续传游标（重连时回传 ``after``）。让服务端编号而不是让
    客户端自己数：某帧 JSON 解析失败被跳过时，本地计数会错位、重连后重复渲染一段。
    """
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
    runs: RunAccess, session_id: str, after: int, execution_id: str | None
) -> AsyncIterator[dict[str, str]]:
    try:
        kwargs = {"run_id": execution_id} if execution_id else {}
        async for seq, event in runs.subscribe(session_id, after, **kwargs):
            yield _sse(seq, event)
    except (RunCursorExpired, RedisConnectionError, RedisTimeoutError):
        yield {"event": "stream_expired", "data": "{}"}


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
                yield {"event": "stream_expired", "data": "{}"}
                return
        await asyncio.sleep(0.5)


@router.post("/{session_id}")
async def chat(
    session_id: str, req: ChatRequest, request: Request
) -> EventSourceResponse:
    """向会话发送消息，SSE 流式返回。

    这里只解析出会话描述（不建工作区）；工作区在该用的时候由 server 层按需准备，
    这样「消息含凭据被拒收」这类请求不会白建一个容器。

    本轮已在跑时返回 409 —— 运行不再挂在请求上，同一个会话并发两轮会互相踩
    （同一个 thread_id、同一个工作区）。
    """
    state = request.app.state
    runs: RunAccess = state.runs
    distributed = isinstance(runs, DistributedRunHub)
    try:
        async with session_mutation(request, session_id) as db:
            session = await resolve_session(request, session_id)
            session_id = session.public_id
            run_id = uuid4().hex
            payload = {
                "clarification_id": req.clarification_id,
                "choice": req.choice,
                "answers": (
                    [answer.model_dump() for answer in req.answers]
                    if req.answers
                    else None
                ),
            }
            if distributed:
                if await job_delivery.pending_execution(db, session.db_id) or await runs.pending_interrupt(session):
                    raise RunInProgress(session_id)
                try:
                    if await runs.is_running(session_id):
                        raise RunInProgress(session_id)
                except (RedisConnectionError, RedisTimeoutError):
                    # PostgreSQL can accept the request while the queue is unavailable.
                    pass
                execution_id = uuid4().hex
                detector = credential_detector(credential_terms(state.settings, session.repo))
                payload["message"] = redact_credentials(req.message, detector)
                payload["actor_id"] = session.request_actor_id
                job_delivery.stage(
                    db, execution_id=execution_id, session_id=session.db_id, thread_id=session_id,
                    run_id=run_id, execution_type="chat", payload=payload,
                )
            else:
                execution_id = await runs.start(session_id, session, req.message, logical_run_id=run_id, **payload)
    except RunInProgress:
        raise HTTPException(
            status_code=409, detail="本轮仍在进行中，等它结束或刷新页面接回。"
        ) from None
    queued = not distributed or await job_delivery.deliver(state.database, runs, execution_id)
    return EventSourceResponse(
        _stream(runs, session_id, 0, execution_id)
        if queued else _wait_for_delivery(state.database, runs, session_id, execution_id),
        headers={"X-Run-ID": run_id, "X-Execution-ID": execution_id},
    )


@router.get("/{session_id}/stream")
async def stream(
    session_id: str, request: Request, after: int = 0, execution_id: str | None = None
) -> EventSourceResponse:
    """只订阅、不启动：刷新或断线后带着游标接回本轮正在跑的流。

    本轮已结束（缓冲还在）也能用 —— 拿到的是完整重放，前端据此把这一轮补全。
    """
    session = await resolve_session(request, session_id, allow_admin_read=True)
    runs: RunAccess = request.app.state.runs
    if "run_id" in request.query_params or after < 0:
        raise HTTPException(status_code=400, detail="请使用 execution_id 和非负游标")
    if execution_id is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", execution_id):
            raise HTTPException(status_code=400, detail="invalid execution_id")
        async with request.app.state.database.session() as db:
            execution = await db.get(ExecutionRun, execution_id)
        if (execution is not None and execution.session_id == session.db_id
                and execution.status == ExecutionStatus.QUEUING):
            raise HTTPException(425, "请求已保存，等待投递", headers={"Retry-After": "2"})
        if execution is None or execution.session_id != session.db_id or execution.status not in ACTIVE:
            try:
                available = await runs.has_run(session.public_id, execution_id)
            except (RedisConnectionError, RedisTimeoutError):
                raise HTTPException(503, "输出流暂不可用，请稍后重试") from None
            if not available:
                raise HTTPException(status_code=410, detail="输出流已过期，请重新加载聊天记录")
    else:
        latest = getattr(runs, "latest_run_id", None)
        execution_id = await latest(session.public_id) if latest is not None else None
        if after > 0:
            raise HTTPException(status_code=409, detail="续读需要提供原轮次 execution_id")
    return EventSourceResponse(
        _stream(runs, session.public_id, after, execution_id),
        headers={"X-Execution-ID": execution_id} if execution_id else None,
    )
