"""Validate model evidence and render the existing memory templates away from the live store."""

from typing import Literal

from deepagents.backends import StoreBackend
from langgraph.store.memory import InMemoryStore
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_coding_harness.agent.middleware.repo_memory_pack import document_entries
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE, memory_store_key
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.memory import (
    MAX_DOCUMENT,
    MAX_INDEX,
    MemoryContext,
    build_memory_tools,
)

from .memory_diagnostics import MemoryRuleError, response_step
from .memory_overview import build_overview, fit_summaries
from .memory_requests import ask, fits, parallel
from .memory_snapshot import MemorySnapshot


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


_GROUPS = {
    "foundation": {"profile", "directory", "architecture"},
    "business": {"domain", "feature"},
    "engineering": {"contract", "operation", "gaps", "risks"},
}
_REQUIRED = {("profile", ""), ("directory", ""), ("architecture", "overview"), ("architecture", "modules")}
_GROUP_PROMPT = """为当前提交编写一组中文仓库记忆，仅输出 assigned_kinds 指定类型。overview 给出共享标识和事实，
excerpts 为可用的补充原文。每份只能引用本组 allowed_paths 中的实际证据，覆盖不足时明确说明，不编造。
返回 {"documents":[{"kind":"类型","content":"Markdown 正文","source_paths":["路径"]}]}。
整仓合计不超过 40 份。每份至多 10000 字、20 个来源。除 profile、directory、gaps、risks 外指定唯一英文小写短横线 slug 和中文 title。
foundation 必含 profile（每行 - **字段**：值，字段仅限技术栈、启动方式、测试 / 构建、已知约定）、
directory、architecture 的 overview 和 modules，沿用模块标识描述依赖关系。
business 为每个已规划领域输出对应 slug 的 domain。按证据补充 feature 的入口、流程、异常和测试，
每个 feature 指定 domain 字段引用上述领域 slug。engineering 按证据写契约、运行、测试或风险。不要手写索引。"""


class GroupDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documents: list[Document] = Field(min_length=1, max_length=40)


async def _generate_groups(model, snapshot, terms, outline):
    groups = []
    supplied = set()
    # Give shared files to one writer only. Other writers can use the validated outline.
    for name, topics in (("business", outline.domains), ("engineering", outline.engineering),
                         ("foundation", outline.modules)):
        if not topics:
            continue
        with response_step("prepare", group=name):
            paths = sorted({path for topic in topics for path in topic.source_paths})
            payload = {
                "commit": snapshot.commit, "group": name, "assigned_kinds": sorted(_GROUPS[name]),
                "overview": outline.model_dump(), "allowed_paths": paths, "excerpts": {},
            }
            if not fits(model, _GROUP_PROMPT, payload):
                # Keep global identifiers and only this group's facts in narrow windows.
                payload["overview"] = {
                    "module_ids": [m.slug for m in outline.modules],
                    "domain_ids": [d.slug for d in outline.domains],
                    "evidence": [topic.model_dump() for topic in topics],
                }
                if not fit_summaries(model, _GROUP_PROMPT, payload, payload["overview"]["evidence"], step=name):
                    raise MemoryRuleError("分组证据超出文档生成预算。", "group_budget_exceeded")
            for path in paths:
                if path not in supplied:
                    payload["excerpts"][path] = snapshot.excerpts[path]
                    if fits(model, _GROUP_PROMPT, payload):
                        supplied.add(path)
                    else:
                        del payload["excerpts"][path]
            groups.append(payload)

    async def write(payload):
        group = payload["group"]
        with response_step("request", group=group) as info:
            response = await ask(model, _GROUP_PROMPT, payload, info=info)
            info.step = "parse"
            try:
                docs = GroupDraft.model_validate_json(response).documents
            except ValidationError as exc:
                info.observe_invalid_document(exc, response)
                raise
            info.step = "validate"
            _validate_group(group, docs, payload["allowed_paths"], terms, outline)
            return docs

    batches = await parallel(groups, write)
    with response_step("merge"):
        docs = Draft(documents=[doc for batch in batches for doc in batch]).documents
        return _finalize_documents(docs, snapshot, terms)


def _doc_error(message, reason, index, doc, field):
    return MemoryRuleError(message, reason, "documents", index, field, document_kind=doc.kind)


def _require_foundation(seen, message):
    if not _REQUIRED.issubset(seen):
        kind, slug = min(_REQUIRED - seen)
        reason = f"missing_architecture_{slug}" if kind == "architecture" else "missing_required_document"
        raise MemoryRuleError(message, reason, "documents", document_kind=kind)


def _validate_group(group, docs, paths, terms, outline):
    for index, doc in enumerate(docs):
        if doc.kind not in _GROUPS[group]:
            raise _doc_error("分组草稿包含未分配的文档类型。", "unassigned_kind", index, doc, "kind")
    seen = _validate_entries(docs, paths, terms)
    if group == "foundation":
        _require_foundation(seen, "基础文档不完整。")
    if group == "business":
        domains = {topic.slug for topic in outline.domains}
        message = "业务文档与已核验领域不一致。"
        for index, doc in enumerate(docs):
            if doc.kind == "domain" and doc.slug not in domains:
                raise _doc_error(message, "unexpected_domain", index, doc, "slug")
        if {doc.slug for doc in docs if doc.kind == "domain"} != domains:
            raise MemoryRuleError(message, "missing_domain", "documents", document_kind="domain")
        for index, doc in enumerate(docs):
            if doc.kind == "feature" and doc.domain not in domains:
                raise _doc_error(message, "unknown_feature_domain", index, doc, "domain")


async def generate_documents(model, snapshot: MemorySnapshot, terms: tuple[str, ...], *, progress=None) -> list[Document]:
    payload = {"commit": snapshot.commit, "paths": snapshot.paths, "excerpts": snapshot.excerpts}
    if len(snapshot.paths) <= 8 and fits(model, _PROMPT, payload):
        docs = Draft.model_validate_json(await ask(model, _PROMPT, payload)).documents
    else:
        if progress:
            progress("overview")
        outline = await build_overview(model, snapshot, terms)
        if progress:
            progress("groups")
        return await _generate_groups(model, snapshot, terms, outline)
    return _finalize_documents(docs, snapshot, terms)


def _finalize_documents(docs, snapshot, terms):
    partial = sum("[... omitted" in text for text in snapshot.excerpts.values())
    if len(snapshot.excerpts) < len(snapshot.paths) or partial:
        scope = (f"全量分析范围：{len(snapshot.paths)} 个候选文件中读取 {len(snapshot.excerpts)} 个，"
                 f"其中 {partial} 个仅截取部分内容。未覆盖部分请核验代码。")
        for index, doc in enumerate(docs):
            if doc.kind == "directory":
                doc.content += "\n\n" + scope
                if len(doc.content) > MAX_DOCUMENT:
                    raise _doc_error("目录文档超出长度上限。", "directory_too_long", index, doc, "content")
    return validate_documents(docs, snapshot.excerpts, terms)


def _validate_entries(docs, paths, terms):
    seen = set()
    for index, doc in enumerate(docs):
        for field in ("content", "summary", "title", "slug", "domain"):
            text = getattr(doc, field)
            if redact(text, terms) != text:
                raise _doc_error("仓库记忆包含敏感内容。", "sensitive_document", index, doc, field)
        if not set(doc.source_paths).issubset(paths):
            raise _doc_error("记忆缺少当前快照的代码证据。", "unknown_source", index, doc, "source_paths")
        single = doc.kind in ("profile", "directory", "gaps", "risks")
        message = "记忆文档名称缺失或重复。"
        if single == bool(doc.slug):
            raise _doc_error(message, "unexpected_slug" if single else "missing_slug", index, doc, "slug")
        if (doc.kind, doc.slug) in seen:
            raise _doc_error(message, "duplicate_document", index, doc, "slug")
        if doc.kind == "architecture" and doc.slug == "directory":
            raise _doc_error(message, "reserved_slug", index, doc, "slug")
        seen.add((doc.kind, doc.slug))
    return seen


def validate_documents(docs, paths, terms) -> list[Document]:
    seen = _validate_entries(docs, paths, terms)
    _require_foundation(seen, "记忆主索引内容不完整。")
    for index, doc in enumerate(docs):
        if doc.kind == "feature" and ("domain", doc.domain) not in seen:
            raise _doc_error("功能引用了不存在的领域。", "unknown_feature_domain", index, doc, "domain")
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
    catalog = {root + entry.path for entry in document_entries(text)}
    if (len(text) > MAX_INDEX or any(not key.startswith(root) for key in files)
            or catalog != files.keys() - {index}):
        raise ValueError("仓库记忆索引引用无效。")
    return files
