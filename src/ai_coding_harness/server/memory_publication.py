"""Publish an owned document set and its recovery receipt atomically."""

from __future__ import annotations

from contextlib import asynccontextmanager
from hashlib import sha256

from langgraph.store.base import GetOp, PutOp
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field, model_validator

from ai_coding_harness.agent.middleware.repo_memory_pack import document_entries
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE

from .memory_basis import DocumentLink, PriorMemory
from .memory_draft import Draft, VerifiedDraft
from .memory_plan import Module

_RECEIPTS = ("repository_memory_publications",)
_INDEPENDENT = ("/history/changes.md", "/working/decisions.md")


class Publication(BaseModel):
    repository_id: int
    version: int
    base_ref: str
    previous: str | None
    commit: str
    draft: VerifiedDraft
    digests: dict[str, str]
    modules: dict[str, Module] = Field(default_factory=dict)
    links: list[DocumentLink] = Field(default_factory=list)

    def prior(self):
        return PriorMemory(
            tuple(self.draft.documents), self.modules,
            {link.key: link.modules for link in self.links},
            body_dependencies={link.key: link.upstream for link in self.links if link.upstream},
        )

    @model_validator(mode="after")
    def check_commits(self):
        if any(doc.verified_commit != self.commit for doc in self.draft.documents):
            raise ValueError("文档验证提交与发布提交不一致。")
        keys = {(d.kind, d.slug) for d in self.draft.documents}
        if self.links and (len(self.links) != len(keys) or {link.key for link in self.links} != keys
                           or any(not set(link.upstream) <= keys for link in self.links)):
            raise ValueError("发布记录的文档关联不完整。")
        return self


def _digest(value):
    return sha256(value["content"].encode()).hexdigest()


def _matches(item, digest):
    return (item is not None and isinstance(item.value, dict)
            and isinstance(item.value.get("content"), str) and _digest(item.value) == digest)


async def read_publication(store, index, rid):
    item = await store.aget(_RECEIPTS, index)
    if not item:
        return None
    # Old receipts included PR coverage. Only the verified snapshot and files matter.
    data = item.value
    # Earlier publishers rendered the entire draft at one fixed commit. Never
    # repair a partially stamped receipt or write back during a read.
    if isinstance(data, dict) and isinstance(data.get("draft"), dict):
        docs = data["draft"].get("documents")
        if isinstance(docs, list) and all(
            isinstance(doc, dict) and "verified_commit" not in doc for doc in docs
        ):
            legacy = Draft.model_validate(data["draft"])
            data = {**data, "draft": VerifiedDraft.at_commit(legacy.documents, data.get("commit"))}
    result = Publication.model_validate(data)
    root = index.removesuffix("index.md")
    if (result.repository_id != rid or index not in result.digests
            or any(not key.startswith(root) or ".." in key or key.endswith(_INDEPENDENT)
                   for key in result.digests)):
        raise ValueError("发布记录不属于目标仓库。")
    return result


async def published_text(store, publication, key):
    """Verify owned content. The two independent sidecars are authorized by the catalog."""
    item = await store.aget(MEMORIES_NAMESPACE, key)
    if item is None:
        return None
    text = item.value["content"]
    if not isinstance(text, str):
        raise TypeError("记忆文档格式无效。")
    if not key.endswith(_INDEPENDENT) and _digest(item.value) != publication.digests.get(key):
        raise ValueError("记忆文档与发布记录不一致。")
    return text


async def intact(store, publication, index):
    files = await store.abatch([GetOp(MEMORIES_NAMESPACE, key) for key in publication.digests])
    owned = dict(zip(publication.digests, files, strict=True))
    if not all(_matches(owned[key], digest) for key, digest in publication.digests.items()):
        return False
    root = index.removesuffix("index.md")
    catalog = {
        root + entry.path for entry in document_entries(owned[index].value["content"])
        if "/" + entry.path not in _INDEPENDENT
    }
    return catalog == owned.keys() - {index}


@asynccontextmanager
async def publication_store(store, settings, db):
    if not isinstance(store, AsyncPostgresStore):
        yield store
    elif settings.resolved_database_url == settings.postgres_async_url:
        connection = await db.connection()
        raw = await connection.get_raw_connection()
        yield AsyncPostgresStore(raw.driver_connection)
    elif isinstance(store.conn, AsyncConnectionPool):
        async with store.conn.connection() as conn, conn.transaction():
            yield AsyncPostgresStore(conn)
    else:
        async with store.lock, store.conn.transaction():
            yield AsyncPostgresStore(store.conn)


async def publish_documents(store, files, index, publication):
    prior = await read_publication(store, index, publication.repository_id)
    if prior and prior.version >= publication.version:
        raise ValueError("拒绝覆盖更高版本的仓库记忆。")
    owned = prior.digests if prior else {}
    keys = sorted(set(files) | owned.keys())
    previous = await store.abatch([GetOp(MEMORIES_NAMESPACE, key) for key in keys])
    writes = []
    root = index.removesuffix("index.md")
    changes = {"added": [], "modified": [], "removed": []}
    for key, old in zip(keys, previous, strict=True):
        if old is not None:
            if key.endswith(_INDEPENDENT):
                continue
            if key not in files and not _matches(old, owned[key]):
                raise ValueError("待删除文档已被独立修改。")
            writes.append(PutOp(("memory_backups", str(publication.version)), key, old.value))
        if key in files and not key.endswith(_INDEPENDENT):
            publication.digests[key] = _digest(files[key])
        if not key.endswith(_INDEPENDENT):
            if old is None and key in files:
                changes["added"].append(key.removeprefix(root))
            elif old is not None and key not in files:
                changes["removed"].append(key.removeprefix(root))
            elif old is not None and not _matches(old, publication.digests[key]):
                changes["modified"].append(key.removeprefix(root))
        # A missing file is a deletion only if this repository previously published it.
        writes.append(PutOp(MEMORIES_NAMESPACE, key, files.get(key)))
    writes.append(PutOp(_RECEIPTS, index, publication.model_dump(mode="json")))
    await store.abatch(writes)
    return changes
