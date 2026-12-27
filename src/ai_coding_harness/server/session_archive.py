"""Export an idle session's chat and rotate the workspace into a new session."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.session_repositories import list_bindings
from ai_coding_harness.db.models import (
    AgentSession,
    ExecutionRun,
    Plan,
    PullRequest,
    SessionArchive,
    SessionRecord,
    SessionRecordDetail,
    WorkTaskRepository,
)
from ai_coding_harness.server.archive_storage import (
    ObjectStore,
    archive_digest,
    discard_uncommitted_archive,
)

CHUNK_RECORDS = 100


async def unfinished_session_tasks(
    db: AsyncSession, *, session_id: int, user_id: int | None, lock: bool = False,
) -> list[WorkTaskRepository]:
    """Use recorded ownership, never infer it just from a shared repository."""
    from sqlalchemy import and_, or_

    known_plan = select(Plan.id).where(Plan.session_id == session_id)
    audit_here = select(ExecutionRun.id).where(
        ExecutionRun.task_id == WorkTaskRepository.id, ExecutionRun.session_id == session_id,
    ).exists()
    audit_elsewhere = select(ExecutionRun.id).where(
        ExecutionRun.task_id == WorkTaskRepository.id, ExecutionRun.session_id != session_id,
    ).exists()
    query = select(WorkTaskRepository).where(
        WorkTaskRepository.user_id == user_id, WorkTaskRepository.status.in_(("active", "pr_open")),
        ~select(PullRequest.id).where(
            PullRequest.id == WorkTaskRepository.pull_request_id, PullRequest.state.in_(("merged", "closed")),
        ).exists(),
        or_(
            WorkTaskRepository.plan_id.in_(known_plan),
            and_(WorkTaskRepository.plan_id.is_(None), or_(
                WorkTaskRepository.session_id == session_id,
                and_(WorkTaskRepository.session_id.is_(None), audit_here, ~audit_elsewhere),
            )),
        ),
    ).order_by(WorkTaskRepository.id)
    return list(await db.scalars(query.with_for_update() if lock else query))


def archive_task_version(tasks: list[WorkTaskRepository]) -> str:
    payload = [(task.id, task.status, task.updated_at.isoformat(), task.pull_request_id) for task in tasks]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


class ArchiveConflict(ValueError):
    pass


async def write_archive(
    database: Database, session: AgentSession, destination: Path
) -> int:
    chunks: list[dict] = []
    count = 0
    cursor = 0
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        async with database.session() as db:
            repositories = await list_bindings(db, session.id)
            single = repositories[0] if len(repositories) == 1 else None
            while True:
                result = await db.execute(
                    select(SessionRecord, SessionRecordDetail)
                    .outerjoin(SessionRecordDetail, SessionRecordDetail.record_id == SessionRecord.id)
                    .where(SessionRecord.session_id == session.id, SessionRecord.id > cursor)
                    .order_by(SessionRecord.id)
                    .limit(CHUNK_RECORDS)
                )
                rows = result.all()
                if not rows:
                    break
                lines = [
                    json.dumps(
                        {
                            "id": record.id,
                            "run_id": record.run_id,
                            "type": record.type,
                            "summary": record.summary,
                            "ref_id": record.ref_id,
                            "created_at": record.created_at.isoformat(),
                            "content": detail.content if detail else None,
                            "extra": detail.extra if detail else None,
                        },
                        ensure_ascii=False,
                    )
                    for record, detail in rows
                ]
                cursor = rows[-1][0].id
                name = f"records/chunk-{len(chunks) + 1:04}.ndjson"
                chunks.append({"name": name, "first_id": rows[0][0].id, "last_id": cursor})
                count += len(rows)
                await asyncio.to_thread(archive.writestr, name, "\n".join(lines) + "\n")
        archive.writestr("index.json", json.dumps(chunks))
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "format": "ai-coding-harness-chat-archive",
                    "version": 1,
                    "session_id": str(session.public_id),
                    "user_id": session.user_id,
                    "platform": single.platform if single else None,
                    "owner": single.owner if single else None,
                    "repo": single.name if single else None,
                    "repositories": [
                        {"platform": item.platform, "owner": item.owner, "repo": item.name}
                        for item in repositories
                    ],
                    "record_count": count,
                    "first_record_id": chunks[0]["first_id"] if chunks else None,
                    "last_record_id": cursor or None,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                ensure_ascii=False,
            ),
        )
    return count


async def store_archive(
    database: Database,
    store: ObjectStore,
    session: AgentSession,
) -> tuple[str, str, int, int]:
    key = f"u{session.user_id}/{session.public_id}/session-archive-{uuid.uuid4()}.zip"

    def save(path: Path) -> tuple[str, int]:
        with path.open("rb") as file:
            sha256 = archive_digest(file)
        size = path.stat().st_size
        try:
            store.save(key, path, sha256)
        except Exception:
            discard_uncommitted_archive(store, key)
            raise
        return sha256, size

    with TemporaryDirectory() as directory:
        path = Path(directory) / "chat.zip"
        count = await write_archive(database, session, path)
        sha256, size = await asyncio.to_thread(save, path)
    return key, sha256, size, count



def read_archive_page(
    store: ObjectStore,
    entry: SessionArchive,
    before_id: int | None,
    limit: int,
) -> tuple[list[dict], bool, int | None]:
    records: list[dict] = []
    with store.open(entry.object_key, entry.size_bytes) as file, ZipFile(file) as archive:
        chunks = json.loads(archive.read("index.json"))
        for chunk in reversed(chunks):
            if before_id is not None and chunk["first_id"] >= before_id:
                continue
            lines = archive.read(chunk["name"]).splitlines()
            for line in reversed(lines):
                record = json.loads(line)
                if before_id is None or record["id"] < before_id:
                    records.append(record)
                    if len(records) > limit:
                        page = list(reversed(records[:limit]))
                        return page, True, page[0]["id"]
    return list(reversed(records)), False, None

async def seal_session(
    db: AsyncSession, *, session_id: int, key: str, sha256: str, size: int, count: int,
) -> SessionArchive:
    source = await db.get(AgentSession, session_id, with_for_update=True)
    if source is None or source.status != "active":
        raise ArchiveConflict("会话状态已改变，请刷新后重试")
    actual_count = await db.scalar(
        select(func.count()).select_from(SessionRecord).where(SessionRecord.session_id == session_id)
    )
    if actual_count != count:
        raise ArchiveConflict("聊天记录在归档期间发生变化，请重试")
    source.status = "archived"
    entry = SessionArchive(
        session_id=source.id, object_key=key, sha256=sha256,
        size_bytes=size, record_count=count,
    )
    db.add(entry)
    await db.execute(delete(SessionRecord).where(SessionRecord.session_id == session_id))
    await db.flush()
    return entry
