"""Per-document evidence for the unified planner. No model calls or live store writes."""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import BaseModel

from .memory_draft import VerifiedDocument
from .memory_increment import CommitChanges
from .memory_plan import Action, Delete, Key, Module, Reuse, Write
from .memory_plan_errors import Issue, PlanError, document_path


@dataclass(frozen=True)
class PriorMemory:
    """Trusted receipt or recovered documents, with optional prior module associations."""

    documents: tuple[VerifiedDocument, ...] = ()
    modules: dict[str, Module] = field(default_factory=dict)
    associations: dict[Key, list[str]] = field(default_factory=dict)
    failed: frozenset[Key] = frozenset()
    body_dependencies: dict[Key, list[Key]] = field(default_factory=dict)


@dataclass(frozen=True)
class Impact:
    direct: list[str]
    modules: list[str]
    unavailable: list[str]


class DocumentLink(BaseModel):
    key: Key
    modules: list[str]
    upstream: list[Key]


def publication_links(plan, prior):
    links = []
    for key, op in plan.analysis.documents.entries():
        if isinstance(op, Write):
            links.append(DocumentLink(key=key, modules=op.modules,
                                      upstream=[ref.key for ref in op.requires_body]))
        elif isinstance(op, Reuse):
            links.append(DocumentLink(key=key, modules=prior.associations.get(key, []),
                                      upstream=prior.body_dependencies.get(key, [])))
    return links


def affected_modules(modules: dict[str, Module], changed: set[str]) -> set[str]:
    affected = {
        name for name, module in modules.items()
        if not changed.isdisjoint(module.source_paths)
    }
    while True:
        expanded = affected | {
            name for name, module in modules.items()
            if not affected.isdisjoint(module.dependencies)
        }
        if expanded == affected:
            return affected
        affected = expanded


@dataclass(frozen=True)
class PlanningBasis:
    prior: PriorMemory
    deltas: dict[str, CommitChanges]
    impacts: dict[Key, Impact]
    require_full: bool

    @classmethod
    def build(cls, prior, deltas, paths, *, force):
        affected = {
            base: affected_modules(prior.modules, delta.paths) for base, delta in deltas.items()
        }
        impacts = {}
        for doc in prior.documents:
            key = (doc.kind, doc.slug)
            delta = deltas[doc.verified_commit]
            impacts[key] = Impact(
                sorted(delta.paths.intersection(doc.source_paths)),
                sorted(affected[delta.base].intersection(prior.associations.get(key, []))),
                sorted(set(doc.source_paths) - paths),
            )
        return cls(prior, deltas, impacts, force or not prior.documents)

    def catalog(self):
        result = []
        for doc in self.prior.documents:
            key = (doc.kind, doc.slug)
            impact = self.impacts[key]
            item = doc.model_dump(include={"kind", "slug", "domain", "verified_commit", "source_paths"})
            if not self.require_full:
                item.update(title=doc.title, summary=doc.summary,
                            modules=self.prior.associations.get(key, []),
                            affected_modules=impact.modules, changed_sources=impact.direct)
                if key in self.prior.body_dependencies:
                    item["requires_body"] = [
                        {"kind": kind, "slug": slug}
                        for kind, slug in self.prior.body_dependencies[key]
                    ]
            item.update(missing_sources=impact.unavailable,
                        failed=not self.require_full and key in self.prior.failed)
            result.append(item)
        return result

    def deletion_paths(self):
        # A non-ancestor baseline has no reliable range. Only directly missing
        # sources can support a deletion when comparing the old and new inventories.
        return {
            (doc.kind, doc.slug): (
                self.deltas[doc.verified_commit].paths
                if self.deltas[doc.verified_commit].ancestor
                else set(self.impacts[doc.kind, doc.slug].unavailable)
            )
            for doc in self.prior.documents
        }

    def validate_actions(self, actions: dict[Key, Action]):
        issues = []
        messages = []

        def invalid(path, reason, message):
            issues.append(Issue(path, reason))
            messages.append(message)

        if not self.require_full:
            for key in sorted(self.prior.failed - actions.keys()):
                invalid(document_path(key), "missing_failed_action", "规划遗漏待重做的失败文档。")
        deletion_paths = self.deletion_paths()
        for doc in self.prior.documents:
            key = (doc.kind, doc.slug)
            action = actions[key]
            delta = self.deltas[doc.verified_commit]
            if isinstance(action, Delete):
                if not set(action.evidence) <= deletion_paths[key]:
                    invalid((*document_path(key), "evidence"), "invalid_deletion_evidence", "删除证据与文档验证提交不匹配。")
            elif isinstance(action, Reuse):
                upstream = self.prior.body_dependencies.get(key, [])
                if any(not isinstance(actions.get(dep), Reuse) for dep in upstream):
                    invalid(document_path(key), "upstream_changed", "上游正文已变化，依赖该正文的草稿不能复用。")
                impact = self.impacts[key]
                if key in self.prior.failed or not delta.complete or not delta.ancestor:
                    invalid(document_path(key), "invalid_reuse", "未完成或变更范围不可靠的文档不能复用。")
                if (impact.direct or impact.modules) and not action.reason:
                    invalid((*document_path(key), "reason"), "missing", "复用可能受影响的文档必须说明依据。")
        if issues:
            raise PlanError(" ".join(dict.fromkeys(messages)), issues)
