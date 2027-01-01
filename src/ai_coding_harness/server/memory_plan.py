"""Validate one analysis result and bind draft responses to its numbered documents."""

from __future__ import annotations

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import Field

from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.memory import render_profile

from .memory_diagnostics import MemoryRuleError, ResponseInfo
from .memory_draft import _FOUNDATION, _REQUIRED, Document, _validate_entries
from .memory_plan_errors import Issue, PlanError, document_path, reserved_issues
from .memory_protocol import (
    BatchPayload,
    DraftBody,
    PathText,
    ProfileBody,
    ProfileContent,
    Sources,
    WireModel,
    decode_object,
)

Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)]
Summary = Annotated[str, Field(max_length=180, pattern=r"\S")]
Title = Annotated[str, Field(max_length=120, pattern=r"^[^\n\r`]*[^\s`][^\n\r`]*$")]
Key = tuple[str, str]


class Repository(WireModel):
    summary: Summary
    tech_stack: list[Title]
    entrypoints: list[PathText]
    source_paths: Sources


class Module(WireModel):
    name: Title
    summary: Summary
    dependencies: list[Slug]
    source_paths: Sources


class BodyReference(WireModel):
    kind: str = Field(min_length=1, max_length=32)
    slug: Slug | None = None

    @property
    def key(self) -> Key:
        return self.kind, self.slug or ""


class Write(WireModel):
    op: Literal["create", "update"]
    source_paths: Sources
    title: Title | None = None
    summary: Summary | None = None
    modules: list[Slug] = Field(default_factory=list)
    domain: Slug | None = None
    call_chain: list[Title] = Field(default_factory=list)
    requires_body: list[BodyReference] = Field(default_factory=list, max_length=39)


class Reuse(WireModel):
    op: Literal["reuse"]
    reason: Summary | None = None


class Delete(WireModel):
    op: Literal["delete"]
    reason: Summary
    evidence: Sources


Action = Annotated[Write | Reuse | Delete, Field(discriminator="op")]
FixedAction = Annotated[Write | Reuse, Field(discriminator="op")]


class Foundation(WireModel):
    profile: FixedAction
    directory: FixedAction
    overview: FixedAction
    modules: FixedAction


class Documents(WireModel):
    foundation: Foundation
    architecture: dict[Slug, Action]
    domain: dict[Slug, Action]
    feature: dict[Slug, Action]
    contract: dict[Slug, Action]
    operation: dict[Slug, Action]
    gaps: Action | None
    risks: Action | None

    def entries(self):
        for field, key in _FOUNDATION.items():
            yield key, getattr(self.foundation, field)
        for kind in ("architecture", "domain", "feature", "contract", "operation"):
            for slug, action in getattr(self, kind).items():
                yield (kind, slug), action
        for kind in ("gaps", "risks"):
            action = getattr(self, kind)
            if action is not None:
                yield (kind, ""), action


class AnalysisPlan(WireModel):
    action: Literal["submit_plan"]
    scope: Literal["full", "incremental"]
    repository: Repository
    modules: dict[Slug, Module]
    documents: Documents


@dataclass(frozen=True)
class Target:
    key: Key
    spec: Write

    @property
    def dependencies(self) -> frozenset[Key]:
        return frozenset(ref.key for ref in self.spec.requires_body)


@dataclass(frozen=True)
class CheckedPlan:
    analysis: AnalysisPlan
    targets: dict[str, Target]


def batch_template(targets: dict[str, Target]) -> dict:
    return {
        number: {
            "content": dict.fromkeys(ProfileContent.model_fields) if target.key[0] == "profile" else "",
            "source_paths": [],
        }
        for number, target in targets.items()
    }


def _check_text(value, terms):
    if isinstance(value, str):
        if redact(value, terms) != value:
            raise PlanError("规划包含敏感信息。", [Issue((), "sensitive_plan")])
    elif isinstance(value, list):
        for item in value:
            _check_text(item, terms)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_text(key, terms)
            _check_text(item, terms)


def parse_plan(
    raw: str, *, paths: set[str], previous: list[Document], changes: set[str],
    terms: tuple[str, ...], require_full: bool = False,
) -> CheckedPlan:
    """paths is the allowed snapshot. changes may also contain deleted paths."""
    data = decode_object(raw)
    plan = AnalysisPlan.model_validate(data)
    _check_text(data, terms)
    issues = []
    messages = []

    def invalid(path, reason, message, **metrics):
        issues.append(Issue(path, reason, metrics))
        messages.append(message)

    if (require_full or not previous) and plan.scope != "full":
        invalid(("scope",), "full_required", "本次需要完整规划。")
    for name in ("source_paths", "entrypoints"):
        if not set(getattr(plan.repository, name)) <= paths:
            invalid(("repository", name), "unknown_source", "分析来源不在目标快照中。")
    for slug, module in plan.modules.items():
        if not set(module.source_paths) <= paths:
            invalid(("modules", slug, "source_paths"), "unknown_source", "分析来源不在目标快照中。")
        if not set(module.dependencies) <= plan.modules.keys():
            invalid(("modules", slug, "dependencies"), "unknown_module", "模块依赖不存在。")

    old = {(doc.kind, doc.slug): doc for doc in previous}
    if len(old) != len(previous):
        raise ValueError("原文档清单包含重复标识。")
    # Duplicate architecture entries must not shadow the authoritative foundation.
    # Collect all conflicts and continue validating independent actions on the parsed copy.
    for issue in reserved_issues(data):
        invalid(issue.path, issue.reason, "补充架构占用保留标识。")
        del plan.documents.architecture[issue.path[-1]]
    actions = dict(plan.documents.entries())
    for key in sorted(old.keys() - actions.keys()):
        invalid(document_path(key), "missing_action", "已有文档缺少明确处置。")
    kept = {key for key, action in actions.items() if not isinstance(action, Delete)}
    if len(kept) > 40:
        invalid(("documents",), "too_many_documents", "规划超出文档总数上限。",
                expected_max=40, actual_length=len(kept))

    targets = {}
    for key, action in actions.items():
        kind, slug = key
        path = document_path(key)
        prior = old.get(key)
        if (action.op == "create") != (prior is None):
            invalid(path, "operation_conflict", "文档操作与已有清单冲突。")
            continue
        if isinstance(action, Delete):
            if not set(action.evidence) <= changes or set(action.evidence).isdisjoint(prior.source_paths):
                invalid((*path, "evidence"), "invalid_deletion_evidence", "删除缺少变更证据。")
            continue
        if isinstance(action, Reuse):
            if plan.scope == "full" or not set(prior.source_paths) <= paths:
                invalid(path, "invalid_reuse", "文档不满足复用条件。")
            domain = prior.domain
        else:
            if not set(action.source_paths) <= paths:
                invalid((*path, "source_paths"), "unknown_source", "出稿来源无效。")
            if not set(action.modules) <= plan.modules.keys():
                invalid((*path, "modules"), "unknown_module", "关联模块无效。")
            if key not in _REQUIRED and slug:
                for name in ("title", "summary"):
                    if not getattr(action, name):
                        invalid((*path, name), "missing", "动态文档缺少标题或摘要。")
            domain = action.domain
            targets[f"D{len(targets) + 1:03}"] = Target(key, action)
        if kind == "feature":
            if not domain or ("domain", domain) not in kept:
                location = path if isinstance(action, Reuse) else (*path, "domain")
                invalid(location, "unknown_domain", "功能引用了不存在的领域。")
        elif domain:
            invalid((*path, "domain"), "unexpected_domain", "仅功能文档可指定所属领域。")
    dependencies = {}
    for target in targets.values():
        refs = target.dependencies
        if not refs <= kept or len(refs) != len(target.spec.requires_body):
            invalid((*document_path(target.key), "requires_body"), "invalid_dependency",
                    "正文依赖不存在、已删除或重复。")
        dependencies[target.key] = refs
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as exc:
        for key in dict.fromkeys(exc.args[1]):
            invalid((*document_path(key), "requires_body"), "dependency_cycle", "文档正文存在循环依赖。")
    if issues:
        raise PlanError(" ".join(dict.fromkeys(messages)), issues)
    return CheckedPlan(plan, targets)


def parse_batch(
    raw: str, *, targets: dict[str, Target], provided_paths: set[str], terms: tuple[str, ...],
    project_url: str, info: ResponseInfo | None = None,
) -> list[Document]:
    """Pass only the current sub-batch and paths actually supplied, including follow-up reads."""
    info = info or ResponseInfo("schema")
    info.numbers = tuple(targets)
    info.step = "schema"
    payload = BatchPayload.validate_python(decode_object(raw))
    if not targets or payload.keys() != targets.keys():
        info.step = "identity"
        info.number = next((n for n in targets if n not in payload), "-")
        reason = "missing_number" if info.number != "-" else "unexpected_number"
        raise MemoryRuleError("返回编号与当前出稿批次不匹配。", reason, "number",
                              expected=len(targets), actual=len(payload))
    docs = []
    for number, target in targets.items():
        kind, slug = target.key
        spec = target.spec
        info.number = number
        if kind == "profile":
            body = ProfileBody.model_validate(payload[number])
            content = render_profile(project_url, body.content.model_dump())
        else:
            body = DraftBody.model_validate(payload[number])
            content = body.content
        docs.append(Document(
            kind=kind, slug=slug, domain=spec.domain or "", title=spec.title or "",
            summary=spec.summary or "", content=content, source_paths=body.source_paths,
        ))
    info.step = "evidence"
    info.number = "-"
    _validate_entries(docs, provided_paths, terms)
    return docs
