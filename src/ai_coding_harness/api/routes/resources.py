"""Resolve chat resource links within the authenticated session."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import logging
import re
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from ai_coding_harness.api.routes.sessions import (
    _archive_source,
    _target_binding,
    get_memory,
    get_memory_document,
)
from ai_coding_harness.api.session_lookup import current_user_id, resolve_session
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao import skill_drafts as drafts
from ai_coding_harness.infra.repo_cache import (
    RepoSpec,
    RepoViewError,
    compare,
    list_branches,
    read_file,
)
from ai_coding_harness.safety.redact import redact, secret_terms
from ai_coding_harness.server.pull_tracking import PullTracker
from ai_coding_harness.server.resources import (
    IMAGE_TYPES,
    PREVIEW_BYTES,
    TRANSFER_BYTES,
    ResourceError,
    artifact_key,
    is_markdown,
    mime_for,
    read_artifact,
    read_sandbox_chunk,
    relative_path,
    workspace_path,
)
from ai_coding_harness.server.turn.common import (
    WORKSPACE_ERROR_MESSAGE,
    load_plan_payload,
)
from ai_coding_harness.session.manager import WorkspaceError
from ai_coding_harness.tools.git import build_git_client
from ai_coding_harness.tools.pr_client import PrLookupError, pull_summary

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/sessions", tags=["resources"])
_CHANGES_MAX_FILES = 200
_CACHE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class ResourcePreview(BaseModel):
    title: str
    format: Literal["markdown", "text", "image", "binary"]
    content: str = ""
    size: int | None = None
    offset: int = 0
    next_offset: int | None = None
    first_line: int = 1
    version: str | None = None
    message: str | None = None
    download_url: str | None = None
    source_url: str | None = None
    changes: dict | None = None


def _number(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 18 or int(value) <= 0:
        raise ResourceError("资源编号无效。")
    return int(value)


def _text_preview(
    title: str, data: bytes, size: int, offset: int, *, first_line: int = 1, **fields,
) -> ResourcePreview:
    try:
        if b"\x00" in data:
            raise ValueError("binary")
        rows = data.split(b"\n", 1000)
        if len(rows) == 1001:
            data = b"\n".join(rows[:1000]) + b"\n"
        decoder = codecs.getincrementaldecoder("utf-8")()
        content = decoder.decode(data, final=offset + len(data) >= size)
        consumed = len(data) - len(decoder.getstate()[0])
    except ValueError:
        return ResourcePreview(title=title, format="binary", size=size, **fields)
    return ResourcePreview(
        title=title, format="markdown" if is_markdown(title) else "text", content=content,
        size=size, offset=offset, first_line=first_line,
        next_offset=offset + consumed if consumed and offset + consumed < size else None,
        **fields,
    )


def _range(header: str | None, size: int) -> tuple[int, int, int]:
    if not header:
        return 0, size, 200
    match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", header)
    if match and size:
        left, right = match.groups()
        if left:
            start, stop = int(left), min(int(right) + 1, size) if right else size
        elif right:
            start, stop = max(0, size - int(right)), size
        else:
            start = stop = 0
        if start < stop:
            return start, stop, 206
    raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{size}"})


def _download_headers(filename: str, start: int, stop: int, size: int, inline: bool) -> dict:
    headers = {
        **_CACHE_HEADERS, "Accept-Ranges": "bytes", "Content-Length": str(stop - start),
        "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(filename, safe='')}",
    }
    if start or stop < size:
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    return headers


def _stream_artifact(store, key, size, start, stop):
    with store.open(key, size) as source:
        source.seek(start)
        remaining = stop - start
        while remaining:
            data = source.read(min(TRANSFER_BYTES, remaining))
            if not data:
                raise OSError("Artifact read ended early")
            remaining -= len(data)
            yield data


async def _artifact_resource(request, session_id, name, offset, download, inline):
    # Archived sessions retain their published resources without re-creating a sandbox.
    session = await _archive_source(request, session_id, allow_admin=True)
    settings = request.app.state.settings
    key = artifact_key(str(session.public_id), name)
    store, item = await asyncio.to_thread(read_artifact, settings, key)
    file_key = key + "/file"
    url = f"/sessions/{session_id}/resources/artifact/{name}"
    if download or inline:
        if inline and item.media_type not in IMAGE_TYPES:
            raise ResourceError("该文件只支持下载。")
        media = item.media_type if inline else "application/octet-stream"
        if (path := store.local_path(file_key)) is not None:
            if not path.is_file():
                raise ResourceError("交付文件不存在。", 404)
            return FileResponse(
                path, media_type=media, filename=item.filename,
                content_disposition_type="inline" if inline else "attachment", headers=_CACHE_HEADERS,
            )
        start, stop, status = _range(request.headers.get("Range"), item.size)
        headers = _download_headers(item.filename, start, stop, item.size, inline)
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{item.size}"
        return StreamingResponse(
            _stream_artifact(store, file_key, item.size, start, stop), media_type=media,
            headers=headers, status_code=status,
        )
    if item.media_type in IMAGE_TYPES:
        return ResourcePreview(
            title=item.filename, format="image", source_url=url + "?inline=true",
            download_url=url + "?download=true", size=item.size,
        )
    if not (item.media_type.startswith("text/") or PurePosixPath(item.filename).suffix.lower()
            in {".json", ".jsonl", ".xml", ".yaml", ".yml", ".log", ".py", ".js", ".ts"}):
        return ResourcePreview(
            title=item.filename, format="binary", size=item.size, download_url=url + "?download=true",
        )

    def read_preview():
        with store.open(file_key, item.size) as source:
            source.seek(offset)
            return source.read(PREVIEW_BYTES)

    data = await asyncio.to_thread(read_preview)
    return _text_preview(item.filename, data, item.size, offset, download_url=url + "?download=true")


async def _sandbox_resource(
    request, session, settings, kind, name, *, offset, line, version, inline, repo_dir,
):
    root, path = workspace_path(
        settings, repo_dir, kind, name, session_id=str(session.public_id),
    )
    if kind == "sandbox" and name.startswith("skill-creator/drafts/"):
        parts = path.split("/", 3)
        actor = current_user_id(request)
        if len(parts) != 4 or actor is None or getattr(session, "user_id", actor) != actor:
            raise ResourceError("本会话中没有该 Skill 草稿文件。", 404)
        _, _, draft_name, file_path = parts
        db = request.app.state.database
        stored = await drafts.draft_file(db, session.db_id, actor, draft_name, file_path)
        if stored is not None:
            data = stored.content
            digest = hashlib.sha256(data).hexdigest()
            title = stored.path.rsplit("/", 1)[-1]
            if version and digest != version:
                raise ResourceError("文件已更新，请重新加载预览。", 409)
            mime = mime_for(title)
            if mime in IMAGE_TYPES:
                if inline:
                    return Response(data, media_type=mime, headers=_CACHE_HEADERS)
                url = f"/sessions/{session.public_id}/resources/sandbox/{quote(name, safe='/')}"
                return ResourcePreview(
                    title=title, format="image", size=len(data),
                    source_url=f"{url}?inline=true&version={digest}",
                )
            if inline:
                raise ResourceError("该文件不支持内嵌显示。")
            first_line = max(1, line - 12) if not offset else 1
            if first_line > 1:
                offset = sum(len(row) for row in data.splitlines(keepends=True)[:first_line - 1])
            preview = _text_preview(
                title, data[offset:offset + PREVIEW_BYTES], len(data), offset,
                version=digest, first_line=first_line,
            )
            preview.content = redact(preview.content, secret_terms(
                session.repo.token if session.repo else None, *settings.code_platform_secret_values(), *settings.model_secret_values(),
            ))
            return preview
        if await drafts.has_draft(db, session.db_id, actor, draft_name):
            raise ResourceError("本会话中没有该 Skill 草稿文件。", 404)
    try:
        runtime = await request.app.state.manager.ensure_runtime(session)
    except WorkspaceError as exc:
        raise ResourceError(WORKSPACE_ERROR_MESSAGE, 409) from exc
    media = mime_for(path)
    chunk = await read_sandbox_chunk(
        runtime.sandbox, root, path, offset=offset, line=max(1, line - 12) if not offset else 1,
    )
    revision = "-".join(map(str, chunk.revision))
    if version and version != revision:
        raise ResourceError("文件已更新，请重新加载预览。", 409)
    title = path.rsplit("/", 1)[-1]
    if media in IMAGE_TYPES:
        if inline:
            async def stream_image():
                current = chunk
                while True:
                    yield current.data
                    next_offset = current.offset + len(current.data)
                    if next_offset >= chunk.size:
                        return
                    current = await read_sandbox_chunk(
                        runtime.sandbox, root, path, offset=next_offset, limit=TRANSFER_BYTES,
                    )
                    if current.revision != chunk.revision:
                        raise OSError("Sandbox image changed during streaming")

            return StreamingResponse(
                stream_image(), media_type=media,
                headers={**_CACHE_HEADERS, "Content-Length": str(chunk.size)},
            )
        url = f"/sessions/{session.public_id}/resources/{kind}/{quote(name, safe='/')}"
        target = f"&session_repo_id={session.target_binding.id}" if kind == "workspace" else ""
        return ResourcePreview(
            title=title, format="image", size=chunk.size, source_url=f"{url}?inline=true&version={revision}{target}",
        )
    if inline:
        raise ResourceError("该文件不支持内嵌显示。")
    preview = _text_preview(
        title, chunk.data, chunk.size, chunk.offset,
        version=revision, first_line=chunk.first_line,
        message="二进制文件可发布后下载。" if b"\x00" in chunk.data else None,
    )
    preview.content = redact(preview.content, secret_terms(
        session.repo.token if session.repo else None, *settings.code_platform_secret_values(), *settings.model_secret_values()
    ))
    return preview


async def _repo_resource(settings, session, name, ref, linked):
    if not settings.repo_view_enabled:
        raise ResourceError("代码面板已关闭。", 404)
    spec = RepoSpec.from_session(session)
    if linked:
        branches = sorted(
            (branch.name for branch in await list_branches(settings, spec)), key=len, reverse=True,
        )
        ref = next((branch for branch in branches if name.startswith(branch + "/")), "")
        if ref:
            name = name[len(ref) + 1:]
        else:
            ref, _, name = name.partition("/")
    file = await read_file(settings, spec, ref=ref, path=relative_path(name), allow_commit=True)
    title = file.path.rsplit("/", 1)[-1]
    return ResourcePreview(
        title=title, format="text" if file.text is not None else "binary", size=file.size,
        content=redact(file.text or "", secret_terms(session.repo.token, *settings.model_secret_values())),
        message=f"文件超过仓库缓存的预览上限（{file.size} 字节）。" if file.too_big else None,
    )


def plan_progress(payload):
    labels = {"awaiting_confirmation": "待确认", "pending": "待执行", "executing": "执行中",
              "failed": "执行失败", "done": "已完成", "superseded": "已被新方案替代"}
    status = labels.get(payload["status"], payload["status"])
    steps = payload["steps"]
    if steps:
        status += f" · 步骤已完成 {sum(item['status'] == 'done' for item in steps)}/{len(steps)}"
    return status


@router.get("/{session_id}/resources/{resource_ref:path}", response_model=ResourcePreview)
async def read_resource(
    session_id: str, resource_ref: str, request: Request,
    ref: str = Query("", max_length=256), offset: int = Query(0, ge=0, le=2**53 - 1),
    line: int = Query(1, ge=1, le=10_000_000),
    version: str = Query("", max_length=160), download: bool = False, inline: bool = False,
    session_repo_id: int | None = None,
):
    kind, _, name = resource_ref.partition("/")
    try:
        if kind == "artifact":
            return await _artifact_resource(request, session_id, name, offset, download, inline)
        session = await resolve_session(request, session_id)
        if download or (inline and kind not in {"workspace", "sandbox"}):
            raise ResourceError("该资源没有已发布的下载文件。", 404)
        manager = request.app.state.manager
        settings = manager.settings_for(session)
        db = request.app.state.database
        repo_dir = ""
        if kind in {"repo", "repo-link", "workspace", "pr"}:
            binding = _target_binding(session, session_repo_id)
            repo_dir = binding.checkout_subdir
            session = session.for_repository(binding.id)
        if kind == "plan":
            async with db.session() as sql:
                plan = await dao.get_plan(sql, session_id=session.db_id, plan_id=_number(name))
                if plan is None or plan.status == "draft":
                    raise ResourceError("本会话中没有这份方案。", 404)
                if plan.status == "closed":
                    return ResourcePreview(title=f"方案 #{plan.id}", format="markdown",
                                           message="方案已关闭，已从可执行方案中删除。")
                payload = await load_plan_payload(sql, plan)
            return ResourcePreview(
                title=payload["title"] or f'方案 #{payload["plan_id"]}',
                format="markdown", content=payload["content"], message=plan_progress(payload),
            )
        if kind == "review":
            async with db.session() as sql:
                found = await dao.get_review(sql, session_id=session.db_id, review_id=_number(name))
            if found is None:
                raise ResourceError("本会话中没有这份评审。", 404)
            review, findings = found
            body = review.report_markdown or review.summary or ""
            if findings:
                body += "\n\n" + "\n".join(
                    f"- **{finding.title}** — {finding.file_path or ''} {finding.description}"
                    for finding in findings
                )
            return ResourcePreview(title=f"评审 #{review.id}", format="markdown", content=body)
        if kind == "memory":
            if name in {"", "index.md"}:
                snapshot = await get_memory(session_id, request, session_repo_id)
                title = "仓库记忆"
            else:
                snapshot = await get_memory_document(session_id, relative_path(name), request, session_repo_id)
                title = snapshot.path or "仓库记忆"
            content = "\n\n".join(part for part in (snapshot.notice, snapshot.content) if part)
            return ResourcePreview(title=title, format="markdown", content=content)
        if kind == "pr":
            number = _number(name)
            client = build_git_client(settings, session.repo)
            tracker = PullTracker(
                settings, db, session.repo, session.db_id, client,
                store=getattr(request.app.state, "store", None),
            )
            try:
                raw, _ = await tracker.lookup(number)
            except PrLookupError as exc:
                raise ResourceError(str(exc), 502) from exc
            pull = pull_summary(raw)
            base, head = raw.get("base") or {}, raw.get("head") or {}
            base_sha, head_sha = base.get("sha"), head.get("sha")
            changes = None
            if settings.repo_view_enabled and all(
                isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
                for sha in (base_sha, head_sha)
            ):
                try:
                    files = await compare(settings, RepoSpec.from_session(session), base=base_sha, head=head_sha)
                    changes = {"base": base_sha, "head": head_sha, "total": len(files),
                               "files": [asdict(file) for file in files[:_CHANGES_MAX_FILES]]}
                except RepoViewError:
                    pass
            return ResourcePreview(
                title=f"PR #{number} · {pull['title']}", format="markdown",
                content=f"**{pull['state']}** · {pull['author']}\n\n" + str(raw.get("body") or ""),
                source_url=f"{session.repo.web_url.rstrip('/')}/"
                           f"{'pulls' if session.repo.platform.value == 'gitee' else 'pull'}/{number}",
                changes=changes,
            )
        if kind in {"workspace", "sandbox"}:
            return await _sandbox_resource(
                request, session, settings, kind, name, offset=0 if inline else offset,
                line=1 if inline else line, version=version, inline=inline, repo_dir=repo_dir,
            )
        if kind in {"repo", "repo-link"}:
            return await _repo_resource(settings, session, name, ref, linked=kind == "repo-link")
        raise ResourceError("未知的资源类型。", 404)
    except ResourceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except RepoViewError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        status = 404 if exc.response.status_code == 404 else 502
        raise HTTPException(status_code=status, detail="代码平台未能返回该资源。") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("资源读取失败：kind=%s error=%s", kind, type(exc).__name__)
        raise HTTPException(status_code=503, detail="资源暂时不可用，请稍后重试。") from exc
