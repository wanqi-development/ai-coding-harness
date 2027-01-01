"""One bounded read-only agent for repository analysis and document planning."""

from __future__ import annotations

import json
from pathlib import PurePosixPath

from .memory_basis import PlanningBasis, PriorMemory
from .memory_budget import Evidence, NodeContext
from .memory_diagnostics import response_step
from .memory_evidence import EvidenceReader, follow_up_read
from .memory_increment import change_materials
from .memory_overview import _sources
from .memory_plan import CheckedPlan, _check_text, parse_plan
from .memory_plan_errors import Issue, PlanError, document_path
from .memory_plan_repair import submit
from .memory_protocol import decode_object
from .memory_requests import input_limit, request_tokens
from .memory_snapshot import _MANIFESTS, _MAX_FILES, read_excerpts

_INSTRUCTION = """你是只读仓库分析与规划 Agent。轻量分析固定提交，梳理模块、依赖和业务入口，不写正文。
每轮只返回一个 JSON 对象。可选动作示例：
{"action":"list_directory","path":"."}
{"action":"read_file","path":"src/api.py","start_line":1,"end_line":80}
{"action":"search_paths","query":"order","limit":20}
{"action":"search_code","query":"create_order","limit":10}
检索上限 1–100。补读时可附 summary 字符串，简述已有事实及待核验目标，供历史压缩使用。
文件清单与路径命中只用于定位，不能证明代码内容。计划中的新证据仅引用已见正文的目标文件。
参考 previous 各文档的 verified_commit 和对应 changes。材料中 diff 是变更证据，旧路径不能作为新正文来源。
检查新增功能、删除、重命名、模块依赖、间接影响和 failed 项。incomplete 表示补读结果不全。
paths 仅列部分文件时按需检索。changes 中 count 为总变更数，complete=false 时不可假定清单完整。
require_full 为真必须全量。证据不足先补读，无法判断范围时扩大到全量，不确定的文档重写。
提交时一次返回如下结构（替换示例，保留所有分组）：
{"action":"submit_plan","scope":"full","repository":{"summary":"概述","tech_stack":["Python"],
"entrypoints":["app.py"],"source_paths":["app.py"]},"modules":{"app":{"name":"应用","summary":"入口",
"dependencies":[],"source_paths":["app.py"]}},"documents":{"foundation":{
"profile":{"op":"create","source_paths":["app.py"]},"directory":{"op":"create","source_paths":["app.py"]},
"overview":{"op":"create","source_paths":["app.py"]},"modules":{"op":"create","source_paths":["app.py"]}},
"architecture":{},"domain":{},"feature":{},"contract":{},"operation":{},"gaps":null,"risks":null}}
scope 为 full 或 incremental。已有项必须逐份给出操作，沿用已有标识。新建 create，重写 update。
动态文档按类型分组，键是小写英文数字短横线 slug。create/update 附中文 title、summary、source_paths、
关联模块 modules，feature 还须用 domain 指向有效领域 slug，可附 call_chain 字符串数组。
只在确实需要上游正文时附 requires_body 数组，例如 [{"kind":"domain","slug":"orders"}]。
previous 中 requires_body 指向的上游有重写或删除时，依赖其正文的旧稿不能复用。
无 slug 的文档只填 kind。普通模块或领域引用无需正文，不要创建循环依赖。
模块 dependencies 引用存在的模块。摘要最多180字，标题最多120字，每项来源1–20条，合计最多40份。
四项 foundation 不可删除。gaps 和 risks 各为无 slug 单例操作对象，不存在时填 null。
增量未受影响可用 {"op":"reuse"}。直接或间接命中时须附 reason 说明复用依据。
无祖先关系、差异不完整、来源消失或失败项禁止复用。全量禁止复用。
删除用 {"op":"delete","reason":"移除依据","evidence":["旧路径"]}，须匹配该项验证提交的变更及原来源。"""


def _inventory(basis: PlanningBasis):
    """Keep diff text in budgeted materials, separate from compact operation metadata."""
    changes, materials = {}, []
    for base, delta in basis.deltas.items():
        entries = {}
        for path, item in delta.changes.items():
            entries[path] = {k: v for k, v in item.items() if k in {"action", "old_path"}}
            if "text" in item and not basis.require_full:
                text = json.dumps({k: v for k, v in item.items() if k.endswith("text")},
                                  ensure_ascii=False)
                materials.append(Evidence(path, text, f"diff {base}", priority=2))
        changes[base] = {
            "ancestor": delta.ancestor, "complete": delta.complete,
            "count": len(entries), "paths": entries,
        }
    return changes, materials


def _fit_inventory(fixed, limit):
    # Never drop the old catalog or silently claim a truncated comparison is complete.
    # Each delta already has its own affected and missing source lists in the catalog.
    incomplete = [d for d in fixed["changes"].values() if not d["complete"]]
    while request_tokens(_INSTRUCTION, fixed) > limit // 2:
        if any(d["paths"] for d in incomplete):
            for delta in incomplete:
                paths = delta["paths"]
                delta["paths"] = dict(list(paths.items())[:len(paths) // 2])
        elif fixed["paths"]:
            fixed["paths"] = fixed["paths"][:len(fixed["paths"]) // 2]
        else:
            break


async def _prepare(reader, basis, model, settings):
    changes, materials = _inventory(basis)
    changed = {p for delta in basis.deltas.values() for p in delta.paths}
    ordered = sorted(reader.files, key=lambda p: (
        not basis.require_full and p not in changed,
        PurePosixPath(p).name.lower() not in _MANIFESTS, p,
    ))
    selected = ordered[:_MAX_FILES]
    excerpts = await read_excerpts(
        reader.sandbox, reader.directory, reader.files, selected, reader.terms,
    )
    materials.extend(Evidence(path, text, "目标快照", int(path in changed))
                     for path, text in excerpts.items())
    fixed = {
        "commit": reader.commit, "require_full": basis.require_full,
        "constraints": {
            "architecture": "overview 和 modules 只在 foundation 中各处置一次，architecture 禁用这两个键和 directory。",
            "slug": "最多64字符", "call_chain": "数组每项最多120字，长调用链拆成多个短步骤。",
        },
        "previous": basis.catalog(), "changes": changes,
        "failed": [] if basis.require_full else sorted([kind, slug] for kind, slug in basis.prior.failed),
        "previous_modules": {} if basis.require_full else {
            key: module.model_dump() for key, module in basis.prior.modules.items()
        },
        "paths": selected, "total_paths": len(ordered),
    }
    _fit_inventory(fixed, input_limit(model, cap=settings.memory_analysis_input_tokens))
    _check_text(fixed, reader.terms)
    context = NodeContext(model, settings, "analysis", _INSTRUCTION, fixed, materials)
    supplied = _sources([
        item for item in context.data["materials"]
        if "excerpt" in item and item["summary"] == "目标快照"
    ])
    return context, supplied


def _validate_sources(plan: CheckedPlan, supplied: set[str]):
    repo = plan.analysis.repository
    sources = {("repository", "source_paths"): repo.source_paths, ("repository", "entrypoints"): repo.entrypoints}
    for slug, module in plan.analysis.modules.items():
        sources["modules", slug, "source_paths"] = module.source_paths
    for target in plan.targets.values():
        sources[(*document_path(target.key), "source_paths")] = target.spec.source_paths
    issues = [Issue(path, "unprovided_source") for path, paths in sources.items() if not set(paths) <= supplied]
    if issues:
        raise PlanError("规划引用了未提供正文的目标文件。", issues)


async def analyze(
    sandbox, directory, commit, model, settings, terms, *, prior: PriorMemory, force: bool, on_rebuild=None,
) -> CheckedPlan:
    reader = await EvidenceReader.open(sandbox, directory, commit, terms)
    if not reader.files:
        raise ValueError("目标提交没有合规的仓库材料。")
    bases = {doc.verified_commit for doc in prior.documents}
    deltas = await change_materials(sandbox, directory, commit, bases, terms) if bases else {}
    basis = PlanningBasis.build(prior, deltas, set(reader.files), force=force)
    if on_rebuild and any(not d.complete or not d.ancestor for d in deltas.values()):
        await on_rebuild()
    context, supplied = await _prepare(reader, basis, model, settings)

    def validate(raw, info):
        plan = parse_plan(
            raw, paths=set(reader.files), previous=list(prior.documents),
            changes=set().union(*basis.deletion_paths().values()),
            terms=terms, require_full=basis.require_full,
        )
        info.step = "evidence"
        _validate_sources(plan, supplied)
        info.step = "validate"
        basis.validate_actions(dict(plan.analysis.documents.entries()))
        return plan

    while True:
        raw = await context.invoke()
        try:
            action = decode_object(raw)
        except ValueError:
            # Let the submission loop diagnose malformed or ambiguous JSON.
            break
        if action.get("action") == "submit_plan" or "documents" in action:
            break
        with response_step("explore") as info:
            info.finish = context.finish
            supplied.update(await follow_up_read(context, reader, action))
    return await submit(context, raw, terms, validate)
