"""Safe planning diagnostics. Paths refer to the wire JSON, never Pydantic union tags."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydantic import ValidationError

from ai_coding_harness.safety.redact import redact

from .memory_diagnostics import _ERRORS, MemoryRuleError, failure_fields
from .memory_draft import _FOUNDATION

_GROUPS = {"architecture", "domain", "feature", "operation", "contract"}
_FIELDS = {
    "action", "scope", "repository", "summary", "tech_stack", "entrypoints", "source_paths", "modules",
    "documents", "name", "dependencies", "foundation", "profile", "directory", "overview", "architecture",
    "domain", "feature", "operation", "contract", "gaps", "risks", "op", "title", "call_chain",
    "requires_body", "kind", "slug", "reason", "evidence",
}


def document_path(key):
    if key in _FOUNDATION.values():
        return ("documents", "foundation", next(k for k, v in _FOUNDATION.items() if v == key))
    return ("documents", *key) if key[1] else ("documents", key[0])


@dataclass(frozen=True)
class Issue:
    path: tuple
    reason: str
    metrics: dict = field(default_factory=dict)

    def safe(self, terms):
        parts = []
        for part in self.path:
            dynamic = parts == ["modules"] or (len(parts) == 2 and parts[0] == "documents" and parts[1] in _GROUPS)
            if dynamic:
                if not (isinstance(part, str) and len(part) <= 64
                        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", part) and redact(part, terms) == part):
                    part = "<unknown>"
            elif type(part) is not int and part not in _FIELDS:
                part = "<unknown>"
            parts.append(part)
        return Issue(tuple(parts), self.reason, self.metrics)

    def detail(self):
        location = ""
        for part in self.path:
            if type(part) is int:
                location += f"[{part}]"
            else:
                location += ("." if location else "") + part
        return {"field": location or "$", "reason": self.reason, **self.metrics}


class PlanError(MemoryRuleError):
    def __init__(self, message, issues):
        super().__init__(message, "rule_violation")
        self.issues = issues


def reserved_issues(data):
    documents = data.get("documents") if isinstance(data, dict) else None
    group = documents.get("architecture") if isinstance(documents, dict) else None
    if not isinstance(group, dict):
        return []
    return [Issue(("documents", "architecture", name), "reserved_slug")
            for name in ("directory", "overview", "modules") if name in group]


def _wire_path(loc, data):
    path = []
    node = data
    for part in loc:
        if part == "[key]":
            continue
        if isinstance(node, dict) and part in ("create", "update", "reuse", "delete") and node.get("op") == part:
            continue
        path.append(part)
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list) and type(part) is int and 0 <= part < len(node):
            node = node[part]
        else:
            node = None
    return tuple(path)


def _schema_issue(error, data):
    reason = error["type"] if error["type"] in _ERRORS else "validation_error"
    path = _wire_path(error["loc"], data)
    context = error.get("ctx", {})
    value = error.get("input")
    metrics = {}
    if error["loc"][-1:] == ("[key]",):
        metrics["invalid_key"] = True
    if reason in {"string_too_long", "too_long", "string_too_short", "too_short"}:
        bound = "max" if reason.endswith("long") else "min"
        limit = context.get(bound + "_length")
        if type(limit) is int and isinstance(value, (list, str, dict)):
            metrics = {"expected_" + bound: limit, "actual_length": len(value)}
    if reason.endswith("_type"):
        metrics = {"expected_type": reason.removesuffix("_type"), "actual_type": type(value).__name__}
    if reason in {"union_tag_invalid", "union_tag_not_found"}:
        path += ("op",)
    return Issue(path, reason, metrics)


def plan_issues(exc, data, terms):
    if isinstance(exc, ValidationError):
        issues = [_schema_issue(error, data) for error in exc.errors(include_url=False)]
        issues.extend(reserved_issues(data))
    elif isinstance(exc, PlanError):
        issues = exc.issues
    else:
        info = failure_fields(exc)
        issues = [Issue((), info["reason"], {k: info[k] for k in ("line", "column") if k in info})]
    return [issue.safe(terms) for issue in issues]
