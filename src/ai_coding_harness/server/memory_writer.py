"""Batch-specific prompts and evidence. Only validated, commit-stamped drafts may leave a writer."""

from __future__ import annotations

from dataclasses import dataclass

from ai_coding_harness.tools.memory import MAX_FIELD, inspect_profile

from .memory_budget import Evidence, NodeContext
from .memory_diagnostics import MemoryRuleError, response_step
from .memory_draft import _REQUIRED, VerifiedDocument, _validate_entries
from .memory_evidence import EvidenceReader, follow_up_read
from .memory_plan import CheckedPlan, Key, Reuse, Target, batch_template, parse_batch
from .memory_protocol import decode_object
from .memory_requests import input_limit, output_limit, request_tokens
from .memory_snapshot import read_excerpts

WRITERS = {
    "foundation": (
        "profile 的 content 是固定 JSON 对象，禁止写 Markdown 列表或项目地址。"
        "tech_stack 技术栈、startup 启动方式、test_build 测试与构建、conventions 已知约定，"
        "四个键都须返回。每个值为不超过 300 字的非空单行字符串，缺少证据填 null。"
        "其余编号的 content 仍为 Markdown 字符串。"
        "directory 写语义目录和入口，overview 写系统架构，modules 写模块职责及依赖。"
    ),
    "architecture": "说明架构专题的边界、协作关系和关键实现。",
    "domain": "说明业务领域的职责、规则、数据流及相关模块。",
    "feature": "说明所属领域、功能入口、实现调用链、异常分支及测试。",
    "contract": "说明接口、输入输出、约束、错误处理及调用方。",
    "operation": "依据配置和脚本说明启动、构建、测试或部署步骤。",
    "gaps": "说明已检查的范围、缺失信息及待核实事项，不把未发现当成不存在。",
    "risks": "根据证据说明具体风险、触发条件与影响。",
}
_INSTRUCTION = """只为本批 template 中的编号写中文正文，按模板填写对象或 Markdown 字符串。每轮只返回一个 JSON 对象。
最终严格填充 template，编号不得增删。每项仅含 content 和 source_paths，不添加标题元数据、索引或文件头。
每份正文至多10000字，引用1至20个实际已读源码路径。目录和路径检索结果不能作为正文证据。
需要补读时可先返回一个动作，可附 summary 保留关键事实和待核实目标。支持以下格式：
{"action":"list_directory","path":"."} 或 {"action":"read_file","path":"src/app.py","start_line":1,"end_line":80}
{"action":"search_paths","query":"app","limit":10} 或 {"action":"search_code","query":"main","limit":10}
"""
# Estimated body size, plus the actual encoded envelope and source paths below.
_BODY_TOKENS = 1500


@dataclass(frozen=True)
class Batch:
    writer: str
    numbers: tuple[str, ...]
    blocked: bool = False


def writer_for(key: Key) -> str:
    return "foundation" if key in _REQUIRED else key[0]


def _instruction(writer):
    return _INSTRUCTION + WRITERS[writer]


def _fixed(commit, plan: CheckedPlan, targets: dict[str, Target], upstream, prior):
    analysis = plan.analysis
    foundation = writer_for(next(iter(targets.values())).key) == "foundation"
    module_ids = {name for t in targets.values() for name in t.spec.modules}
    for name in tuple(module_ids):
        module_ids.update(analysis.modules[name].dependencies)
    domains = {t.spec.domain for t in targets.values() if t.spec.domain}
    fixed = {
        "commit": commit,
        "repository": analysis.repository.model_dump(),
        "modules": {
            key: module.model_dump() for key, module in analysis.modules.items()
            if foundation or key in module_ids
        },
        "domains": {
            slug: spec.model_dump(exclude_none=True)
            for slug, spec in analysis.documents.domain.items() if slug in domains
        },
        "targets": {
            number: {"kind": target.key[0], "slug": target.key[1],
                     **target.spec.model_dump(exclude_none=True)}
            for number, target in targets.items()
        },
        "upstream": [
            doc.model_dump(include={"kind", "slug", "content", "source_paths"})
            for doc in upstream
        ],
        "template": batch_template(targets),
    }
    # A reused domain has only an operation in the current plan. Supply its
    # validated metadata, but never infer a dependency on its full body.
    for doc in prior.documents:
        if (doc.kind == "domain" and doc.slug in domains
                and isinstance(analysis.documents.domain[doc.slug], Reuse)):
            fixed["domains"][doc.slug].update(
                title=doc.title, summary=doc.summary, source_paths=doc.source_paths,
            )
    if foundation:
        fixed["plan"] = analysis.documents.model_dump(exclude_none=True)
    return fixed


def fits_batch(ctx, commit, plan, targets, upstream):
    output = batch_template(targets)
    for number, target in targets.items():
        output[number]["source_paths"] = target.spec.source_paths
    if len(targets) * _BODY_TOKENS + request_tokens("", output) > output_limit(ctx.model):
        return False
    writer = writer_for(next(iter(targets.values())).key)
    data = {"context": _fixed(commit, plan, targets, upstream, ctx.prior), "materials": [], "history": []}
    return request_tokens(_instruction(writer), data) <= input_limit(
        ctx.model, cap=ctx.settings.memory_draft_input_tokens,
    )


async def write_batch(ctx, commit, plan, batch, upstream) -> tuple[VerifiedDocument, ...]:
    targets = {number: plan.targets[number] for number in batch.numbers}
    if not fits_batch(ctx, commit, plan, targets, upstream):
        raise MemoryRuleError("单份文档超出出稿预算。", "group_budget_exceeded")
    reader = await EvidenceReader.open(ctx.sandbox, ctx.directory, commit, ctx.terms)
    _validate_entries(upstream, reader.files, ctx.terms)
    if any(doc.verified_commit != commit for doc in upstream):
        raise ValueError("上游文档尚未验证到目标提交。")
    fixed = _fixed(commit, plan, targets, upstream, ctx.prior)
    paths = list(dict.fromkeys(p for t in targets.values() for p in t.spec.source_paths))
    excerpts = await read_excerpts(ctx.sandbox, ctx.directory, reader.files, paths, ctx.terms)
    materials = [Evidence(path, text, "目标快照") for path, text in excerpts.items()]
    context = NodeContext(ctx.model, ctx.settings, "draft", _instruction(batch.writer), fixed, materials)
    supplied = {item["path"] for item in context.data["materials"] if "excerpt" in item}
    while True:
        raw = await context.invoke()
        with response_step("decode") as info:
            info.finish = context.finish
            payload = decode_object(raw)
            if "action" in payload:
                info.step = "explore"
                supplied.update(await follow_up_read(context, reader, payload))
                continue
            docs = parse_batch(
                raw, targets=targets, provided_paths=supplied, terms=ctx.terms,
                project_url=ctx.project_url, info=info,
            )
            info.step = "content"
            for number, doc in zip(targets, docs, strict=True):
                if doc.kind == "profile" and (issue := inspect_profile(doc.content)[1]):
                    info.number = number
                    raise MemoryRuleError(
                        "仓库基本信息格式无效。", issue.reason, "content", issue.field,
                        document_kind="profile", expected=MAX_FIELD, actual=issue.length,
                    )
            return tuple(VerifiedDocument(**doc.model_dump(), verified_commit=commit) for doc in docs)
