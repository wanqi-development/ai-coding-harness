"""Build a shared, evidence-bound outline. Intermediate notes never leave the refresh."""

import logging

from pydantic import BaseModel, ConfigDict, Field

from ai_coding_harness.safety.redact import redact

from .memory_diagnostics import MemoryRuleError, response_step
from .memory_requests import ask, fits, input_limit, parallel, request_tokens

logger = logging.getLogger(__name__)

_SUMMARIZE = """提炼本组证据中可核验的入口、模块依赖、业务规则、接口和测试。合并同类项，不得推断缺失内容。
返回 {"evidence":[{"summary":"简明事实","source_paths":["原始证据路径"]}]}，共 1 至 8 项，
每项摘要建议控制在 480 字以内，来源最多 20 条。只引用本组 path 或 source_paths。"""

_OVERVIEW = """基于当前提交的只读材料制定仓库记忆总览。合并同一模块与领域，分配稳定的小写英文短横线标识。
返回 {"modules":[{"slug":"core","summary":"入口、职责和依赖","source_paths":["路径"]}],
"domains":[{"slug":"orders","summary":"主要业务流程及异常","source_paths":["路径"]}],
"engineering":[{"summary":"契约、运行、测试或风险","source_paths":["路径"]}]}。
每项摘要建议控制在 480 字以内，实际来源最多 20 条。modules 必填 1 至 20 项，domains 和 engineering 分别最多 12 项，
无依据时返回空数组。仅引用材料中的 path 或 source_paths，不得推断未读文件的内容。"""


class Evidence(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    summary: str = Field(min_length=1)
    source_paths: list[str] = Field(min_length=1, max_length=20)


class Topic(Evidence):
    slug: str = Field(max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class Notes(BaseModel):
    model_config = ConfigDict(extra="ignore")
    evidence: list[Evidence] = Field(min_length=1, max_length=8)


class Overview(BaseModel):
    model_config = ConfigDict(extra="ignore")
    modules: list[Topic] = Field(min_length=1, max_length=20)
    domains: list[Topic] = Field(max_length=12)
    engineering: list[Evidence] = Field(max_length=12)


def _validate(items, sources, terms, section):
    seen = set()
    for index, item in enumerate(items):
        if not set(item.source_paths).issubset(sources):
            raise MemoryRuleError("总览引用了组外证据。", "unknown_source", section, index, "source_paths")
        if redact(item.summary, terms) != item.summary:
            raise MemoryRuleError("总览包含敏感内容。", "sensitive_summary", section, index, "summary")
        if isinstance(item, Topic):
            if item.slug in seen or redact(item.slug, terms) != item.slug:
                reason = "duplicate_slug" if item.slug in seen else "sensitive_slug"
                raise MemoryRuleError("总览标识重复或无效。", reason, section, index, "slug")
            seen.add(item.slug)


def _sources(materials):
    return {path for item in materials for path in ([item["path"]] if "path" in item else item["source_paths"])}


def fit_summaries(model, instruction, payload, items, *, step):
    """Fit validated summaries in a private request copy. Keep short items and all structured fields."""
    if fits(model, instruction, payload):
        return True
    originals = [item["summary"] for item in items]

    def apply_limit(limit):
        for item, text in zip(items, originals, strict=True):
            item["summary"] = text if len(text) <= limit else text[:limit] + "…"

    # Measure the serialized prompt each time, including escaping, paths and non-ASCII text.
    low, high = 0, max(map(len, originals), default=0)
    while high - low > 1:
        mid = (low + high) // 2
        apply_limit(mid)
        if fits(model, instruction, payload):
            low = mid
        else:
            high = mid
    if not low:
        # No nonempty prefix fits. Restore the input for further grouping or a safe failure.
        for item, text in zip(items, originals, strict=True):
            item["summary"] = text
        return False
    apply_limit(low)
    logger.info(
        "repository_memory summary_trim step=%s count=%d chars_before=%d chars_after=%d",
        step, sum(len(text) > low for text in originals), sum(map(len, originals)),
        sum(len(item["summary"]) for item in items),
    )
    return True


def _batches(model, commit, items):
    """Split on file boundaries first. Split one oversized excerpt at Unicode character boundaries."""
    payload = {"commit": commit, "materials": items}
    if fits(model, _SUMMARIZE, payload):
        yield payload
        return
    if len(items) == 1:
        item = items[0]
        if "summary" in item and fit_summaries(model, _SUMMARIZE, payload, items, step="summarize"):
            yield payload
            return
        text = item.get("excerpt", "")
        if len(text) < 2:
            raise MemoryRuleError("模型窗口无法容纳单项证据。", "evidence_too_large")
        mid = len(text) // 2
        for offset, part in ((0, text[:mid]), (mid, text[mid:])):
            chunk = {**item, "offset": item.get("offset", 0) + offset, "excerpt": part}
            yield from _batches(model, commit, [chunk])
        return
    mid = len(items) // 2
    yield from _batches(model, commit, items[:mid])
    yield from _batches(model, commit, items[mid:])


async def build_overview(model, snapshot, terms):
    async def summarize(payload):
        with response_step("summarize") as info:
            notes = Notes.model_validate_json(await ask(model, _SUMMARIZE, payload, info=info))
            _validate(notes.evidence, _sources(payload["materials"]), terms, "evidence")
        return [item.model_dump() for item in notes.evidence]

    materials = [{"path": path, "excerpt": text} for path, text in snapshot.excerpts.items()]
    payload = {"commit": snapshot.commit, "materials": materials}
    size = request_tokens(_OVERVIEW, payload)
    while size > input_limit(model):
        batches = list(_batches(model, snapshot.commit, payload["materials"]))
        summaries = await parallel(batches, summarize)
        payload["materials"] = [note for group in summaries for note in group]
        if fit_summaries(model, _OVERVIEW, payload, payload["materials"], step="outline"):
            break
        reduced = request_tokens(_OVERVIEW, payload)
        # A non-shrinking summary is a failure, never a reason to re-ask the model.
        if reduced >= size:
            raise MemoryRuleError("分组提炼未能缩小证据范围。", "summary_not_reduced")
        size = reduced

    with response_step("outline") as info:
        outline = Overview.model_validate_json(await ask(model, _OVERVIEW, payload, info=info))
        sources = _sources(payload["materials"])
        for section in ("modules", "domains", "engineering"):
            _validate(getattr(outline, section), sources, terms, section)
    return outline
