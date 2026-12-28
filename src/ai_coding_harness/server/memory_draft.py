"""Validate model evidence and render the existing memory templates away from the live store."""

from typing import Literal

from deepagents.backends import StoreBackend
from langgraph.store.base import GetOp, PutOp
from langgraph.store.memory import InMemoryStore
from pydantic import BaseModel, ConfigDict, Field

from ai_coding_harness.agent.middleware.repo_memory_pack import document_entries
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE, memory_store_key
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.memory import (
    MAX_DOCUMENT,
    MAX_INDEX,
    MemoryContext,
    build_memory_tools,
)

from .memory_snapshot import MemorySnapshot, ask


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal[
        "profile", "directory", "architecture", "domain", "feature", "contract",
        "operation", "gaps", "risks",
    ]
    content: str = Field(min_length=1, max_length=MAX_DOCUMENT)
    slug: str = Field(default="", pattern=r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*)?$", max_length=64)
    domain: str = Field(default="", pattern=r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*)?$", max_length=64)
    title: str = Field(default="", max_length=120, pattern=r"^[^\n\r`]*$")
    summary: str = Field(default="", max_length=180, pattern=r"^[^\n\r`]*$")
    source_paths: list[str] = Field(min_length=1, max_length=20)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documents: list[Document] = Field(min_length=4, max_length=40)


_PROMPT = """为指定提交首次建立中文仓库记忆。目录和文件片段是只读证据，可能不完整，不得编造或包含凭据。
返回 {"documents":[{"kind":"profile","content":"- **技术栈**：...","source_paths":["实际取证路径"]}]}。
每份都要有 content（Markdown 正文，不写文件头）、source_paths（只选 excerpts 中的路径）。
必须输出 profile（每行 - **字段**：值，字段仅限技术栈、启动方式、测试 / 构建、已知约定），
directory（目录和入口）、architecture 的 overview（系统关系）及 modules（模块依赖）。
按证据补充 domain 领域，feature 主要功能的入口、流程、异常、测试，contract 契约，
operation 构建测试部署手册，gaps 已确认的缺口和 risks 风险。无依据则省略。
除 profile、directory、gaps、risks 外每份指定唯一英文小写短横线 slug 和中文 title，
feature 须另给 domain 对应已输出的领域 slug。可给一句 summary。不要手写索引。"""


async def generate_documents(model, snapshot: MemorySnapshot, terms: tuple[str, ...]) -> list[Document]:
    response = await ask(model, _PROMPT, {
        "commit": snapshot.commit, "paths": snapshot.paths, "excerpts": snapshot.excerpts,
    })
    docs = Draft.model_validate_json(response).documents
    seen = set()
    for doc in docs:
        if any(redact(text, terms) != text for text in (doc.content, doc.summary, doc.title, doc.slug, doc.domain)):
            raise ValueError("仓库记忆包含敏感内容。")
        if not set(doc.source_paths).issubset(snapshot.excerpts):
            raise ValueError("记忆缺少当前快照的代码证据。")
        single = doc.kind in ("profile", "directory", "gaps", "risks")
        if single == bool(doc.slug) or (doc.kind, doc.slug) in seen:
            raise ValueError("记忆文档名称缺失或重复。")
        seen.add((doc.kind, doc.slug))
    required = {("profile", ""), ("directory", ""), ("architecture", "overview"),
                ("architecture", "modules")}
    if not required.issubset(seen):
        raise ValueError("记忆主索引内容不完整。")
    if any(("domain", doc.domain) not in seen for doc in docs if doc.kind == "feature"):
        raise ValueError("功能引用了不存在的领域。")
    return sorted(docs, key=lambda d: d.kind == "feature")


async def render_documents(repo, docs: list[Document], commit: str) -> dict[str, dict]:
    # Use StoreBackend's real key and FileData format, without exposing the live store to the model.
    staging = InMemoryStore()
    backend = StoreBackend(store=staging, namespace=lambda _: MEMORIES_NAMESPACE)
    platform = repo.platform.value
    ctx = MemoryContext(platform, repo.owner, repo.repo, backend, prefix="/")
    _, writer = build_memory_tools(ctx)
    for doc in docs:
        result = await writer.coroutine(**doc.model_dump(), verified_commit=commit)
        if not result.startswith(("仓库基本信息已更新", "仓库记忆已更新")):
            raise ValueError("仓库记忆模板校验失败。")
    index = memory_store_key(platform, repo.owner, repo.repo)
    items = await staging.asearch(MEMORIES_NAMESPACE, limit=100)
    files = {item.key: item.value for item in items}
    root = index.removesuffix("index.md")
    text = files[index]["content"]
    if (len(text) > MAX_INDEX or any(not key.startswith(root) for key in files)
            or any(root + entry.path not in files for entry in document_entries(text))):
        raise ValueError("仓库记忆索引引用无效。")
    return files


async def publish_documents(store, files: dict[str, dict], version: int) -> None:
    # The Postgres store groups all non-deleting PutOps into one upsert statement.
    # Preserve previous manual content before replacing unversioned or old-branch files.
    previous = await store.abatch([GetOp(MEMORIES_NAMESPACE, key) for key in files])
    writes = []
    for (key, value), old in zip(files.items(), previous, strict=True):
        if old is not None:
            if key.endswith(("/history/changes.md", "/working/decisions.md")):
                continue
            writes.append(PutOp(("memory_backups", str(version)), key, old.value))
        writes.append(PutOp(MEMORIES_NAMESPACE, key, value))
    await store.abatch(writes)
