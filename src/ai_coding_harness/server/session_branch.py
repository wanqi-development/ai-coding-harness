"""Copy a transcript prefix and repository bindings without sharing execution state."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from uuid import uuid4
from zipfile import ZipFile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import AgentSession, Repository, SessionArchive, SessionRecord, SessionRecordDetail
from ai_coding_harness.server.archive_storage import ObjectStore

_CONVERSATION_TYPES = ("user", "assistant")
logger = logging.getLogger(__name__)


def archived_conversation(store: ObjectStore, entry: SessionArchive, record_id: int | None) -> list[dict]:
    rows = []
    with store.open(entry.object_key, entry.size_bytes) as file, ZipFile(file) as archive:
        for chunk in json.loads(archive.read("index.json")):
            if record_id is not None and chunk["first_id"] > record_id:
                break
            rows.extend(
                row for line in archive.read(chunk["name"]).splitlines()
                if (row := json.loads(line))["type"] in _CONVERSATION_TYPES
                and (record_id is None or row["id"] <= record_id)
            )
    return rows


async def live_conversation(db: AsyncSession, session_id: int, record_id: int | None) -> list[dict]:
    query = (
        select(SessionRecord, SessionRecordDetail)
        .outerjoin(SessionRecordDetail, SessionRecordDetail.record_id == SessionRecord.id)
        .where(SessionRecord.session_id == session_id, SessionRecord.type.in_(_CONVERSATION_TYPES))
        .order_by(SessionRecord.id)
    )
    if record_id is not None:
        query = query.where(SessionRecord.id <= record_id)
    return [
        {"id": row.id, "type": row.type, "summary": row.summary,
         "content": detail.content if detail else None, "extra": detail.extra if detail else None,
         "created_at": row.created_at.isoformat()}
        for row, detail in await db.execute(query)
    ]


async def create_context_branch(
    db: AsyncSession, source: AgentSession, repo: Repository, rows: list[dict], record_id: int | None,
) -> AgentSession:
    if record_id is not None and (
        not rows or rows[-1]["id"] != record_id or rows[-1]["type"] != "assistant"
    ):
        raise ValueError("未找到当前会话中指定的 Agent 回复。")
    child = await dao.create_session(
        db, public_id=uuid4(), user_id=source.user_id,
        git_platform=source.git_platform, gitee_token=source.gitee_token,
        gitee_username=source.gitee_username,
    )
    child.parent_session_id = source.id
    child.fork_record_id = record_id if record_id is not None else (rows[-1]["id"] if rows else None)
    cutoff = rows[-1] if rows else {}
    extra = cutoff.get("extra")
    if cutoff.get("type") == "assistant" and isinstance(extra, dict):
        checkpoint = extra.get("completed_checkpoint_id")
        if isinstance(checkpoint, str) and 0 < len(checkpoint) <= 128:
            child.fork_checkpoint_id = checkpoint
    await dao.create_repository(
        db, session_id=child.id, owner=repo.owner, name=repo.name, url=repo.url, platform=repo.platform,
    )
    from ai_coding_harness.core.codeplatform import parse_repo_url

    for binding in await list_bindings(db, source.id):
        if (binding.platform, binding.owner, binding.name) == (
            repo.platform, repo.owner.lower(), repo.name.lower(),
        ):
            continue
        platform, owner, name = parse_repo_url(binding.url)
        await add_binding(
            db, session_id=child.id, platform=platform.value, owner=owner, name=name,
            url=binding.url,
        )
    for row in rows:
        cloned = await dao.add_record(
            db, session_id=child.id, type=row["type"], summary=row.get("summary"),
            content=row.get("content"), extra={"inherited_context": True},
        )
        cloned.created_at = datetime.fromisoformat(row["created_at"])
    return child


async def inherited_model_messages(db: AsyncSession, session_id: int) -> list[dict[str, str]]:
    query = (
        select(SessionRecord.type, SessionRecordDetail.content, SessionRecordDetail.extra)
        .join(SessionRecordDetail, SessionRecordDetail.record_id == SessionRecord.id)
        .where(
            SessionRecord.session_id == session_id,
            SessionRecordDetail.extra["inherited_context"].as_boolean().is_(True),
        )
        .order_by(SessionRecord.id.desc())
        .limit(24)
    )
    messages = []
    for role, content, extra in await db.execute(query):
        if isinstance(extra, dict) and extra.get("inherited_context") is True and content:
            messages.append({"role": role, "content": content[:6000]})
            if len(messages) >= 24:
                break
    return list(reversed(messages))


async def inherited_checkpoint_messages(database, manager, session_id: int) -> list[dict[str, str]]:
    """Read an exact parent checkpoint; transfer text only, not pending graph state."""
    from langchain_core.messages import AIMessage, HumanMessage
    from sqlalchemy.orm import aliased

    parent = aliased(AgentSession)
    async with database.session() as db:
        if db is None:
            return []
        target = (await db.execute(
            select(parent.public_id, AgentSession.fork_checkpoint_id)
            .join(parent, parent.id == AgentSession.parent_session_id)
            .where(
                AgentSession.id == session_id, AgentSession.user_id == parent.user_id,
                AgentSession.fork_checkpoint_id.is_not(None),
            )
        )).one_or_none()
        fallback = await inherited_model_messages(db, session_id)
    checkpointer = getattr(manager, "_checkpointer", None)
    if not target or checkpointer is None:
        return fallback
    thread_id, checkpoint_id = target
    try:
        item = await checkpointer.aget_tuple({"configurable": {
            "thread_id": str(thread_id), "checkpoint_ns": "", "checkpoint_id": checkpoint_id,
        }})
    except Exception:
        logger.warning("读取父会话 checkpoint 失败，使用已继承的对话：session=%s", session_id, exc_info=True)
        return fallback
    if item is None:
        return fallback
    messages = []
    for message in item.checkpoint.get("channel_values", {}).get("messages", ()):
        if isinstance(message, AIMessage) and not message.tool_calls:
            role = "assistant"
        elif isinstance(message, HumanMessage):
            role = "user"
        else:
            continue
        content = message.text
        if content:
            messages.append({"role": role, "content": content[:6000]})
    return messages[-24:] or fallback
