"""Session lifecycle routes."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping
from copy import copy
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.agent.middleware.repo_memory_pack import document_entries
from ai_coding_harness.api.routes.repository_catalog import registered_urls
from ai_coding_harness.api.schemas import (
    BindRepositoryRequest,
    ClarificationInfo,
    CreateSessionRequest,
    MemoryDocumentRef,
    MemoryDocumentSnapshot,
    MemorySnapshot,
    PlanInfo,
    PullItem,
    PullList,
    RecordItem,
    RecordPage,
    SessionDetail,
    SessionListItem,
    SessionRepositoryItem,
    SessionResponse,
    SessionTitle,
    UsageActor,
    UsageSnapshot,
)
from ai_coding_harness.api.session_guard import session_mutation
from ai_coding_harness.api.session_lookup import (
    can_read_session,
    current_user_id,
    is_session_admin,
    resolve_session,
)
from ai_coding_harness.backends.composite import (
    memory_path,
    read_memory,
    read_memory_document,
)
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.execution_runs import ACTIVE
from ai_coding_harness.db.dao.session_repositories import (
    RepositoryBinding,
    add_binding,
    bindings_by_session,
    list_bindings,
)
from ai_coding_harness.db.dao.structured_plans import STRUCTURED_FORMAT
from ai_coding_harness.db.dao.work_tasks import close_locked_task
from ai_coding_harness.db.models import AgentSession, ExecutionRun, SessionArchive
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.observability.run_log import account_key
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.archive_storage import (
    archive_store,
    discard_uncommitted_archive,
)
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.pull_tracking import refresh_task_pulls
from ai_coding_harness.server.service import WORKSPACE_ERROR_MESSAGE
from ai_coding_harness.server.session_archive import (
    ArchiveConflict,
    archive_task_version,
    read_archive_page,
    seal_session,
    store_archive,
    unfinished_session_tasks,
)
from ai_coding_harness.server.session_branch import (
    archived_conversation,
    create_context_branch,
    live_conversation,
)
from ai_coding_harness.server.turn.common import load_plan_payload
from ai_coding_harness.server.workspace_handoff import transfer_workspace, validate_handoff
from ai_coding_harness.session.context import repository_spec_for
from ai_coding_harness.session.manager import WORKSPACE_READY, WorkspaceError
from ai_coding_harness.session.session_cache import SessionSnapshot
from ai_coding_harness.tools.command_credentials import discard_task_credentials
from ai_coding_harness.tools.git import build_git_client
from ai_coding_harness.tools.pr_client import PULL_OPEN, PrLookupError, pull_summary
from ai_coding_harness.tools.repo_access import RepoAccessError, repository_spec, verify_repo_access

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sessions", tags=["sessions"])


def _repository_items(bindings: Iterable[RepositoryBinding]) -> list[SessionRepositoryItem]:
    return [SessionRepositoryItem.model_validate(binding, from_attributes=True) for binding in bindings]


@router.get("/{session_id}/repositories", response_model=list[SessionRepositoryItem])
async def session_repositories(session_id: str, request: Request) -> list[SessionRepositoryItem]:
    session = await resolve_session(request, session_id)
    return _repository_items(session.repositories.values())


@router.post("/{session_id}/repositories", response_model=list[SessionRepositoryItem], status_code=201)
async def bind_session_repository(
    session_id: str, req: BindRepositoryRequest, request: Request,
) -> list[SessionRepositoryItem]:
    session = await resolve_session(request, session_id)
    (url,) = await registered_urls(request, [req.repository_id])
    settings = request.app.state.manager.settings_for(session)
    try:
        spec = repository_spec(settings, url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if settings.verify_repo_access:
        try:
            await verify_repo_access(settings, spec)
        except RepoAccessError as exc:
            raise HTTPException(403, str(exc)) from None
    try:
        async with session_mutation(request, session_id) as db:
            row = await db.get(AgentSession, session.db_id, with_for_update=True)
            if row is None or row.status != "active" or row.user_id != session.user_id:
                raise HTTPException(409, "会话已变更，请重新打开后再绑定仓库。")
            await add_binding(
                db, session_id=session.db_id, platform=spec.platform.value, owner=spec.owner,
                name=spec.repo, url=spec.web_url,
            )
            return _repository_items(await list_bindings(db, session.db_id))
    except IntegrityError:
        raise HTTPException(409, "当前会话已绑定该仓库。") from None


@router.post("", response_model=SessionResponse)
async def create_session(
    req: CreateSessionRequest, request: Request
) -> SessionResponse:
    """创建独立会话，原子绑定全部已登记仓库，后台准备工作区。"""
    urls = await registered_urls(request, [item.repository_id for item in req.repositories])
    manager = request.app.state.manager
    try:
        created = await manager.create_session(urls, user_id=current_user_id(request))
    except RepoAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    cache = getattr(request.app.state, "session_cache", None)
    if cache is not None:
        session = created.session
        await cache.put(SessionSnapshot.from_session(session))
    manager.start_provisioning(created.session)
    return SessionResponse(
        session_id=created.session.public_id,
        workspace_status=created.workspace_status,
    )


@router.get("", response_model=list[SessionListItem])
async def list_sessions(
    request: Request, limit: int = 50, all_users: bool = False
) -> list[SessionListItem]:
    """会话列表（供前端历史侧栏）。"""
    db = request.app.state.database
    viewer_id = current_user_id(request)
    if all_users and not is_session_admin(request):
        raise HTTPException(status_code=403, detail="只有管理员可以查看全部会话")
    async with db.session() as s:
        rows = await dao.list_sessions_for_user(
            s, limit=limit, user_id=None if all_users else viewer_id
        )
        grouped = await bindings_by_session(s, [row.id for row in rows])
    return [
        SessionListItem(
            session_id=str(sess.public_id),
            title=sess.title,
            repositories=_repository_items(grouped.get(sess.id, ())),
            status=sess.status,
            read_only=viewer_id is not None and getattr(sess, "user_id", None) != viewer_id,
            user_id=getattr(sess, "user_id", None) if all_users else None,
            created_at=sess.created_at,
        )
        for sess in rows
    ]


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session_detail(session_id: str, request: Request) -> SessionDetail:
    """会话详情（含代码工作区状态）；前端轮询它显示「准备中 / 异常」。

    只读状态、**不触发**建工作区 —— 建是 ``POST /sessions/{id}/workspace`` 的事，
    把两者混在一起会让轮询变成「每隔 1.5 秒踢一次沙箱」。
    """
    db = request.app.state.database
    try:
        public_id = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid session_id") from None
    async with db.session() as s:
        row = await dao.get_session_by_public_id(s, public_id=public_id)
        bindings = await list_bindings(s, row.id) if row else ()
    if row is None:
        raise HTTPException(status_code=404, detail="session not found")
    user_id = current_user_id(request)
    owner_id = getattr(row, "user_id", None)
    if not can_read_session(request, owner_id, allow_admin=True):
        raise HTTPException(status_code=404, detail="session not found")
    parent_public_id = None
    parent_id = getattr(row, "parent_session_id", None)
    if parent_id is not None:
        async with db.session() as s:
            parent = await s.get(AgentSession, parent_id)
            if parent is not None and parent.user_id == owner_id:
                parent_public_id = str(parent.public_id)
    runs = request.app.state.runs
    # Read both IDs from one execution, even before its first SSE frame exists.
    execution_id = run_id = None
    if row.status == "active" and isinstance(runs, GatewayRunHub):
        async with db.session() as connection:
            active = await connection.execute(
                select(ExecutionRun.id, ExecutionRun.run_id)
                .where(ExecutionRun.session_id == row.id, ExecutionRun.status.in_(ACTIVE))
                .order_by(ExecutionRun.created_at.desc(), ExecutionRun.id.desc()).limit(1)
            )
            execution_id, run_id = active.first() or (None, None)
    return SessionDetail(
        session_id=str(row.public_id),
        parent_session_id=parent_public_id,
        fork_record_id=getattr(row, "fork_record_id", None),
        title=row.title,
        repositories=_repository_items(bindings),
        status=row.status,
        workspace_status=row.workspace_status,
        running=row.status == "active" and (execution_id is not None or await runs.is_running(str(row.public_id))),
        run_id=run_id,
        execution_id=execution_id,
        read_only=user_id is not None and owner_id != user_id,
        created_at=row.created_at,
    )


@router.patch("/{session_id}/title", response_model=SessionTitle)
async def rename_session(session_id: str, body: SessionTitle, request: Request) -> SessionTitle:
    """Rename a writable session without loading its workspace."""
    user_id = current_user_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="请先登录")
    try:
        public_id = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid session_id") from None

    async with session_mutation(request, session_id) as db:
        row = await dao.get_session_by_public_id(db, public_id)
        if row is None or row.user_id != user_id:
            raise HTTPException(status_code=404, detail="session not found")
        if row.status != "active":
            raise HTTPException(status_code=409, detail="只有活跃会话可以改名")
        row.title = body.title
    return body


@router.post(
    "/{session_id}/workspace",
    response_model=SessionResponse,
)
async def ensure_workspace(session_id: str, request: Request) -> SessionResponse:
    """准备代码工作区并**等它就绪**；幂等，已就绪直接返回。

    用户打开会话时调用。失败返回 409 与固定措辞（原始异常只进日志与库），前端据此
    提示「请重试」——重试就是再调一次本接口。
    """
    session = await resolve_session(request, session_id)
    try:
        async with session_mutation(request, session_id, active_id=session.db_id):
            await request.app.state.manager.ensure_runtime(session)
    except WorkspaceError as exc:
        # 固定措辞：原始异常可能夹带沙箱侧输出，只进日志与 sessions.workspace_error
        raise HTTPException(
            status_code=409, detail=WORKSPACE_ERROR_MESSAGE
        ) from exc
    return SessionResponse(session_id=session_id, workspace_status=WORKSPACE_READY)


@router.get("/{session_id}/records", response_model=RecordPage)
async def get_records(
    session_id: str,
    request: Request,
    limit: int = 20,
    before_id: int | None = None,
    run_id: str | None = None,
) -> RecordPage:
    """会话时间线按 before_id 翻页，指定 run_id 时只读该轮助手快照。"""
    session = await resolve_session(request, session_id, allow_admin_read=True)
    db = request.app.state.database
    async with db.session() as s:
        rows, has_more, next_before_id = await dao.list_records_page(
            s,
            session_id=session.db_id,
            before_id=before_id,
            run_id=run_id,
            limit=max(1, min(limit, 100)),
        )
        items = []
        for rec, det in rows:
            summary = rec.summary
            content = det.content if det else None
            extra = det.extra if det else None
            # An in-place revision keeps the original chat record and its timeline position.
            if (
                rec.type == "plan" and rec.ref_id is not None and isinstance(extra, dict)
                and extra.get("format_version") == STRUCTURED_FORMAT
            ):
                plan = await dao.get_plan(s, session_id=session.db_id, plan_id=rec.ref_id)
                if plan is not None:
                    snapshot = await load_plan_payload(s, plan)
                    summary = snapshot["title"] or summary
                    content = snapshot["content"]
                    extra = {**extra, "status": snapshot["status"], "steps": snapshot["steps"]}
            items.append(RecordItem(
                id=rec.id,
                run_id=rec.run_id,
                type=rec.type,
                summary=summary,
                content=content,
                extra=extra,
                usage=_usage_detail(extra),
                created_at=rec.created_at,
            ))
    return RecordPage(
        items=items,
        has_more=has_more,
        next_before_id=next_before_id,
    )


def _usage_detail(extra: Any) -> dict[str, Any] | None:
    """从记录详情里取出那一轮的 token 账；没有 / 形状不对就返回 ``None``。

    单独提出来是因为它是**唯一**一个前端要按字段读的 ``extra`` 子结构（其余 extra 都是
    各记录类型自己的私事）。形状不对**不报错**：老记录、脏数据都只该让角标不显示。

    主角名顺手归一次（与聚合那条路同一个 ``account_key``）：本功能刚上线的那几轮把主控
    记在了真名下，不归的话消息角标展开后是个英文名，与面板里那行「主控」对不上。
    """
    usage = extra.get("usage") if isinstance(extra, dict) else None
    if not isinstance(usage, dict):
        return None
    by_actor = usage.get("by_actor")
    if not isinstance(by_actor, dict):
        return usage
    return {
        **usage,
        "by_actor": {account_key(str(key)): item for key, item in by_actor.items()},
    }


class ArchiveInfo(BaseModel):
    session_id: str
    successor_session_id: str | None = None
    created_at: datetime
    record_count: int
    size_bytes: int
    sha256: str


class BranchSessionRequest(BaseModel):
    record_id: int | None = Field(default=None, gt=0)
    plan_id: int | None = Field(default=None, gt=0)


class ArchiveTaskItem(BaseModel):
    task_id: int
    title: str
    summary: str
    repository: str
    branch: str
    status: str


class ArchivePreflight(BaseModel):
    tasks: list[ArchiveTaskItem]
    task_version: str


class ArchiveRequest(BaseModel, extra="forbid"):
    continue_tasks_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    abandon_tasks_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


async def _archive_source(request: Request, session_id: str, *, allow_admin: bool = False):
    user_id = current_user_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="请先登录")
    try:
        public_id = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid session_id") from None
    async with request.app.state.database.session() as db:
        source = await dao.get_session_by_public_id(db, public_id=public_id)
    if source is None or not can_read_session(request, source.user_id, allow_admin=allow_admin):
        raise HTTPException(status_code=404, detail="session not found")
    return source


async def _archive_entry(request: Request, session_id: str):
    session = await _archive_source(request, session_id, allow_admin=True)
    async with request.app.state.database.session() as db:
        entry = await db.get(SessionArchive, session.id)
        if entry is None or session.status != "archived":
            raise HTTPException(status_code=404, detail="归档不存在")
        successor = (
            await db.get(AgentSession, entry.successor_session_id)
            if entry.successor_session_id is not None else None
        )
    return entry, successor


@router.get("/{session_id}/archive/preflight", response_model=ArchivePreflight)
async def archive_preflight(session_id: str, request: Request) -> ArchivePreflight:
    source = await _archive_source(request, session_id)
    async with request.app.state.database.session() as db:
        tasks = await unfinished_session_tasks(db, session_id=source.id, user_id=source.user_id)
        return ArchivePreflight(
            task_version=archive_task_version(tasks),
            tasks=[ArchiveTaskItem(
                task_id=task.id, title=task.title, summary=task.current_summary or task.requirement_summary,
                repository="、".join(f"{r.identity.owner_key}/{r.identity.name_key}" for r in task.repositories),
                branch="、".join(r.branch or "未绑定分支" for r in task.repositories), status=task.status,
            ) for task in tasks],
        )


@router.post("/{session_id}/archive", response_model=ArchiveInfo)
async def archive_session(
    session_id: str, request: Request, body: ArchiveRequest | None = None,
) -> ArchiveInfo:
    state = request.app.state
    continuation = body.continue_tasks_version if body else None
    abandon = body.abandon_tasks_version if body else None
    if continuation and abandon:
        raise HTTPException(422, "续接和废弃任务不能同时选择。")
    source = await _archive_source(request, session_id)
    session_id = str(source.public_id)
    if source.status == "archived":
        return await get_archive(session_id, request)
    if abandon:
        session = await resolve_session(request, session_id)
        async with state.database.session() as db:
            candidates = await unfinished_session_tasks(db, session_id=source.id, user_id=source.user_id)
            if not candidates or archive_task_version(candidates) != abandon:
                raise HTTPException(409, "未完成任务已变化，请重新确认归档。")
        try:
            for candidate in candidates:
                await refresh_task_pulls(state.database, session, task_id=candidate.id,
                                         factory=state.manager.workspaces.pull_tracker)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    async with session_mutation(request, session_id) as db:
        source = await db.get(AgentSession, source.id, with_for_update=True)
        if source is None or source.status != "active" or source.user_id != current_user_id(request):
            raise HTTPException(409, "只有自己的活跃会话可以归档。")
        pending = await interrupts.pending_request(db, session_id=source.id)
        if (pending is not None or await job_delivery.pending_execution(db, source.id)
                or await state.runs.is_busy_for_archive(session_id)):
            raise HTTPException(409, "请等当前轮次结束后再归档")
        tasks = await unfinished_session_tasks(
            db, session_id=source.id, user_id=source.user_id, lock=True,
        )
        if (continuation or abandon) != (archive_task_version(tasks) if tasks else None):
            raise HTTPException(409, "未完成任务已变化，请重新确认归档。")
        if continuation:
            try:
                validate_handoff(state.settings, source)
            except ArchiveConflict as exc:
                raise HTTPException(409, str(exc)) from exc
        # Redis keys reference the original session and binding even after the transfer.
        cleanup = [copy(task) for task in tasks]
        try:
            store = archive_store(state.settings)
            key, sha256, size, count = await store_archive(state.database, store, source)
        except Exception as exc:
            logger.exception("归档存储失败：session=%s", session_id)
            raise HTTPException(503, "聊天归档保存失败，请检查归档存储") from exc

        try:
            rows = await live_conversation(db, source.id, None) if continuation else []
            entry = await seal_session(
                db, session_id=source.id, key=key, sha256=sha256, size=size, count=count,
            )
            if continuation:
                await transfer_workspace(db, source, entry, rows, tasks)
                try:
                    await state.manager.release_workspace(session_id, source.sandbox_id)
                except Exception as exc:
                    logger.exception("无法释放原工作区：session=%s", session_id)
                    raise ArchiveConflict("无法确认原沙箱已释放，未移交工作区，请稍后重试。") from exc
                source.sandbox_id = None
            else:
                for task in tasks:
                    try:
                        await close_locked_task(db, task)
                    except ValueError as exc:
                        raise ArchiveConflict(str(exc)) from exc
            await db.flush()
        except Exception as exc:
            # Only discard on a known rollback, never on an ambiguous commit.
            await asyncio.to_thread(discard_uncommitted_archive, store, key)
            if isinstance(exc, ArchiveConflict):
                raise HTTPException(409, str(exc)) from exc
            raise

    if cleanup and getattr(state, "redis", None) is not None:
        try:
            temporary = TemporaryCredentials(state.redis, state.settings)
            for task in cleanup:
                await discard_task_credentials(temporary, state.database, task)
        except Exception:
            logger.exception("清理归档任务临时凭证失败，等待过期：session=%s", session_id)
    state.manager.forget_archived_runtime(session_id)
    cache = getattr(state, "session_cache", None)
    if cache is not None:
        try:
            await cache.invalidate(session_id)
        except Exception:
            logger.exception("清理已归档会话的缓存失败：session=%s", session_id)
    return await get_archive(session_id, request)

@router.get("/{session_id}/archive", response_model=ArchiveInfo)
async def get_archive(session_id: str, request: Request) -> ArchiveInfo:
    entry, successor = await _archive_entry(request, session_id)
    return ArchiveInfo(
        session_id=str(uuid.UUID(session_id)),
        successor_session_id=str(successor.public_id) if successor is not None else None,
        created_at=entry.created_at,
        record_count=entry.record_count,
        size_bytes=entry.size_bytes,
        sha256=entry.sha256,
    )


@router.post("/{session_id}/branches", response_model=SessionResponse, status_code=201)
async def branch_session(
    session_id: str, req: BranchSessionRequest, request: Request,
) -> SessionResponse:
    state = request.app.state
    source = await _archive_source(request, session_id)
    if source.status not in {"active", "archived"}:
        raise HTTPException(409, "当前会话不能创建分支。")
    if req.plan_id is not None:
        raise HTTPException(409, "方案和工作区移交暂不可用，未创建分支。")
    if source.status == "archived":
        async with state.database.session() as db:
            entry = await db.get(SessionArchive, source.id)
        if entry is None:
            raise HTTPException(404, "找不到归档记录。")
        try:
            rows = await asyncio.to_thread(
                archived_conversation, archive_store(state.settings), entry, req.record_id,
            )
        except Exception as exc:
            logger.exception("分支创建时读取归档失败：session=%s", session_id)
            raise HTTPException(503, "无法读取归档记录，未创建分支。") from exc
    async with session_mutation(request, session_id) as db:
        locked = await db.get(AgentSession, source.id, with_for_update=True)
        if locked is None or locked.status != source.status or locked.user_id != source.user_id:
            raise HTTPException(409, "会话状态已变化，请刷新后重试。")
        if locked.status == "active":
            rows = await live_conversation(db, locked.id, req.record_id)
        try:
            branch = await create_context_branch(db, locked, rows, req.record_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return SessionResponse(session_id=str(branch.public_id), workspace_status=branch.workspace_status)


@router.get("/{session_id}/archive/records", response_model=RecordPage)
async def get_archived_records(
    session_id: str, request: Request, limit: int = 20, before_id: int | None = None
) -> RecordPage:
    entry, _ = await _archive_entry(request, session_id)
    try:
        store = archive_store(request.app.state.settings)
        items, has_more, next_before_id = await asyncio.to_thread(
            read_archive_page, store, entry, before_id, max(1, min(limit, 100))
        )
    except Exception as exc:
        logger.warning("读取归档失败：session=%s error=%s", session_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="暂时无法读取聊天归档") from exc
    return RecordPage(
        items=[
            RecordItem(**item, usage=_usage_detail(item["extra"]))
            for item in items
        ],
        has_more=has_more,
        next_before_id=next_before_id,
    )


@router.get("/{session_id}/archive/download")
async def download_archive(session_id: str, request: Request):
    entry, _ = await _archive_entry(request, session_id)
    try:
        store = archive_store(request.app.state.settings)
        if (path := store.local_path(entry.object_key)) is not None:
            if not path.is_file():
                raise OSError("Archive file is missing")
            return FileResponse(path, filename=path.name, media_type="application/zip")
        url = await asyncio.to_thread(store.download_url, entry.object_key)
        if not url:
            raise OSError("Archive download is unavailable")
    except Exception as exc:
        logger.warning("下载归档失败：session=%s error=%s", session_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="暂时无法下载聊天归档") from exc
    return RedirectResponse(url, headers={"Cache-Control": "no-store"})


@router.get("/{session_id}/plan", response_model=PlanInfo | None)
async def get_plan(session_id: str, request: Request) -> PlanInfo | None:
    """该会话最新方案的快照；没有方案返回 null。

    给「打开历史会话 / 刷新页面」还原进度面板用 —— SSE 的 plan 事件只在对话进行中推。
    """
    session = await resolve_session(request, session_id)
    db = request.app.state.database
    async with db.session() as s:
        plan = await dao.get_latest_plan(s, session_id=session.db_id)
        return None if plan is None else PlanInfo(**await load_plan_payload(s, plan))


@router.get("/{session_id}/clarification", response_model=ClarificationInfo | None)
async def get_pending_clarification(
    session_id: str, request: Request
) -> ClarificationInfo | None:
    """当前待回答的意图澄清；刷新页面后前端据此恢复弹窗。"""
    session = await resolve_session(request, session_id)
    data = await request.app.state.service.pending_clarification(session)
    return None if data is None else ClarificationInfo(**data)


def _pull_number(text: str) -> int:
    """编号转数字用于排序；转不出来的当 0（平台理论上只给数字，这里不冒抛异常的险）。"""
    try:
        return int(text)
    except ValueError:
        return 0


def _usage_int(value: Any) -> int:
    """从库里那份 usage 里取一个计数：认不出的当 0。

    只读展示路径，**不冒抛异常的险** —— 一条脏记录不该把整个面板打挂。
    """
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _aggregate_usage(rows: Iterable[Any]) -> UsageSnapshot:
    """把各轮记录里的 ``extra["usage"]`` 汇总成一份会话级快照。

    ``rows`` 是 ``dao.list_records_with_detail`` 的 ``(记录, 详情)`` 二元组序列。
    形状不对的（老数据、别的记录类型、``extra`` 不是 dict）一律跳过，
    但**计入 rounds**：界面要据此说「有 N 轮没有用量数据」。

    主角名走 ``observability.run_log.account_key``：写账与读账共用一个归类规则，
    本功能刚上线的那几轮把主控记在真名下，这里顺手归一次（否则界面上会冒出个英文名）。

    ``by_form`` 是**主控按形态**拆出来的一份（2026-10-20 用户口径）：主控在事件流里只有
    一个名字，不拆的话 qa / analysis / plan / review / coding 全压在同一行里。形态取自
    每轮记录的 ``extra.intent``；子智能体不进这一格（它们本来就是独立的执行主角）。
    """
    per_actor: dict[str, list[int]] = {}
    per_form: dict[str, list[int]] = {}
    totals = [0, 0, 0]
    missing = 0
    rounds = 0
    with_usage = 0
    interrupted = 0
    for _row, detail in rows:
        extra = getattr(detail, "extra", None) if detail is not None else None
        if getattr(_row, "type", "") != "assistant":
            continue
        rounds += 1
        usage = extra.get("usage") if isinstance(extra, dict) else None
        if not isinstance(usage, dict):
            continue
        with_usage += 1
        if usage.get("interrupted"):
            interrupted += 1
        missing += _usage_int(usage.get("missing"))
        round_total = usage.get("totals") if isinstance(usage.get("totals"), dict) else {}
        totals[0] += _usage_int(round_total.get("input"))
        totals[1] += _usage_int(round_total.get("output"))
        by_actor = usage.get("by_actor")
        if not isinstance(by_actor, dict):
            continue
        intent = str(extra.get("intent") or "").strip()
        for key, item in by_actor.items():
            if not isinstance(item, dict):
                continue
            actor = account_key(str(key))
            lines = per_actor.setdefault(actor, [0, 0, 0])
            lines[0] += _usage_int(item.get("input"))
            lines[1] += _usage_int(item.get("output"))
            lines[2] += _usage_int(item.get("calls"))
            totals[2] += _usage_int(item.get("calls"))
            if actor == "main" and intent:
                form = per_form.setdefault(intent, [0, 0, 0])
                form[0] += _usage_int(item.get("input"))
                form[1] += _usage_int(item.get("output"))
                form[2] += _usage_int(item.get("calls"))

    actors = [
        UsageActor(
            key=key,
            input=lines[0],
            output=lines[1],
            calls=lines[2],
            total=lines[0] + lines[1],
        )
        for key, lines in per_actor.items()
        # 花得多的排前面：面板第一眼要看到「钱花在哪」，与 PR 面板「未合并排最前」同一考虑
    ]
    actors.sort(key=lambda item: (-item.total, item.key))
    forms = {
        key: UsageActor(
            key=key,
            input=lines[0],
            output=lines[1],
            calls=lines[2],
            total=lines[0] + lines[1],
        )
        for key, lines in per_form.items()
    }
    return UsageSnapshot(
        totals=UsageActor(
            key="total",
            input=totals[0],
            output=totals[1],
            calls=totals[2],
            total=totals[0] + totals[1],
        ),
        actors=actors,
        by_form=forms,
        rounds=rounds,
        rounds_with_usage=with_usage,
        rounds_interrupted=interrupted,
        missing=missing,
    )


def _target_binding(session, session_repo_id: int | None):
    try:
        return session.get_repository(session_repo_id)
    except ValueError as exc:
        code = 404 if session_repo_id is not None else 422
        raise HTTPException(code, str(exc)) from None


def _target_repo(session, session_repo_id: int | None):
    return repository_spec_for(session, _target_binding(session, session_repo_id))


@router.get("/{session_id}/pulls", response_model=PullList)
async def get_pulls(session_id: str, request: Request, session_repo_id: int | None = None) -> PullList:
    """本仓库的 PR 列表（右栏「PR」标签；``open_count`` 顺带喂主区顶部的角标）。

    **查不到 ≠ 没有**：查询失败一律 502 + 原因，**绝不返回空列表** —— 「这个仓库一个 PR 都
    没有」和「这次没查成」在界面上必须是两句话。这条纪律与仓库记忆同源（见
    ``tools/pr_client.pulls_or_raise``）。

    状态码由 ``pull_summary`` 归一（Gitee 把 merged 写在 state 上、GitHub 看 merged_at），
    与闸门判「有没有未合入的 PR」用的是同一个判定。
    """
    session = await resolve_session(request, session_id)
    manager = getattr(request.app.state, "manager", None)
    settings = (
        manager.settings_for(session)
        if manager is not None
        else request.app.state.settings
    )
    client = build_git_client(settings, _target_repo(session, session_repo_id))
    try:
        raw = await client.all_pulls()
    except PrLookupError as exc:
        raise HTTPException(
            status_code=502, detail=f"查询本仓库 PR 失败：{exc}"
        ) from exc
    items = [
        PullItem(**pull_summary(pull))
        for pull in raw
        if isinstance(pull, Mapping) and str(pull.get("number") or "").strip()
    ]
    # 未合并的排最前，其余按编号倒序（新的在上）：打开面板第一眼要看到「还开着的」
    items.sort(key=lambda item: (item.state != PULL_OPEN, -_pull_number(item.number)))
    return PullList(
        open_count=sum(1 for item in items if item.state == PULL_OPEN), pulls=items
    )


@router.get("/{session_id}/usage", response_model=UsageSnapshot)
async def get_usage(session_id: str, request: Request) -> UsageSnapshot:
    """本会话的 token 消耗（右栏「Token」标签）。

    **聚合视图，不改任何数据**：数据源是各轮 assistant 记录里的 ``extra["usage"]``
    （由 ``server/turn/records.py`` 在轮末写入，按执行主角分类）。

    两条口径都必须如实外传，界面才不会说谎：
    - 本功能上线前的记录**没有**那份数据 —— 回 ``rounds_with_usage`` 让界面说
      「其中 N 轮没有用量数据」，而不是把缺的轮次当 0 消耗；
    - ``missing`` 是「平台没回用量的调用次数」。
    """
    session = await resolve_session(request, session_id)
    db = request.app.state.database
    async with db.session() as s:
        rows = await dao.list_records_with_detail(s, session_id=session.db_id)
    return _aggregate_usage(rows)


@router.get("/{session_id}/memory", response_model=MemorySnapshot)
async def get_memory(session_id: str, request: Request, session_repo_id: int | None = None) -> MemorySnapshot:
    """仓库记忆主索引和按需文档目录（**只读**）。

    记忆原先只活在系统提示词里 —— 模型看得到、用户看不到。这里把它显示出来（右栏「记忆」
    标签）：读的是 StoreBackend 上那一份，与中间件读写的是**同一个 key**。

    **不提供写入、也不提供手动刷新**：QA 可写经过代码验证的分析文档，coding 主控可写
    缺口和长期约束；平台维护 PR 头。界面只读，要更新就走对话。
    """
    session = await resolve_session(request, session_id)
    repo = _target_repo(session, session_repo_id)
    prefix = request.app.state.settings.memories_prefix
    content = await read_memory(
        request.app.state.store,
        repo.platform.value,
        repo.owner,
        repo.repo,
        prefix,
    )
    return MemorySnapshot(
        path=memory_path(repo.platform.value, repo.owner, repo.repo, prefix),
        content=content,
        documents=[
            MemoryDocumentRef(
                path=entry.path,
                summary=entry.summary,
                keywords=list(entry.keywords),
            )
            for entry in document_entries(content)
        ],
    )


@router.get(
    "/{session_id}/memory/document",
    response_model=MemoryDocumentSnapshot,
)
async def get_memory_document(
    session_id: str, path: str, request: Request, session_repo_id: int | None = None,
) -> MemoryDocumentSnapshot:
    """读取主索引「记忆目录」中的一份详情文档。"""
    session = await resolve_session(request, session_id)
    repo = _target_repo(session, session_repo_id)
    prefix = request.app.state.settings.memories_prefix
    index = await read_memory(
        request.app.state.store,
        repo.platform.value,
        repo.owner,
        repo.repo,
        prefix,
    )
    allowed = {entry.path for entry in document_entries(index)}
    if path not in allowed:
        raise HTTPException(status_code=404, detail="记忆文档不在主索引目录中。")
    content = await read_memory_document(
        request.app.state.store,
        repo.platform.value,
        repo.owner,
        repo.repo,
        path,
        prefix,
    )
    if content is None:
        raise HTTPException(status_code=404, detail="记忆文档尚未生成。")
    return MemoryDocumentSnapshot(path=path, content=content)


@router.post("/{session_id}/cancel")
async def cancel_run(session_id: str, request: Request) -> dict[str, bool]:
    """终止该会话正在跑的那一轮（前端「终止」按钮）。

    终止的是「那一轮运行」：本进程在跑的立刻 cancel；挂在别的 worker 上的留终止标记，
    由那边自己取消（配了 Redis 才有多 worker，见 ``server/run_store.py``）。已挂着的
    订阅者随之看到流结束、不再产帧。**不查库、不改会话状态** —— 会话与历史都留着
    （要拆会话走 ``DELETE``），所以没在跑就回 ``{"cancelled": false}``，重按一次也不算错误。
    """
    await resolve_session(request, session_id)
    return {"cancelled": await request.app.state.runs.cancel(session_id)}


@router.delete("/{session_id}")
async def destroy_session(session_id: str, request: Request) -> dict[str, bool]:
    """销毁会话：软取消在飞的构建、终止代码工作区、库里标记 destroyed。

    会话不在内存（后端重启过）时也能删干净 —— 管理器据库里记的 sandbox_id 终止容器，
    不再像以前那样只改个状态、把容器漏在 OpenSandbox 侧。
    """
    session = await resolve_session(request, session_id)
    session_id = session.public_id
    manager = request.app.state.manager
    cache = getattr(request.app.state, "session_cache", None)
    async with session_mutation(request, session_id, active_id=session.db_id):
        if cache is not None:
            await cache.invalidate(session_id)
        # 会话要拆了，正在跑的那一轮留着只会对着废掉的工作区写库
        await request.app.state.runs.cancel(session_id)

        await manager.destroy_session(public_id=session_id, db_id=session.db_id)
    return {"ok": True}
