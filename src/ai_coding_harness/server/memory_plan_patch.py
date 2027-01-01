"""Apply only explicitly authorized planning corrections, on a private copy."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from .memory_plan_errors import Issue, PlanError
from .memory_protocol import WireModel


class Patch(WireModel):
    op: Literal["replace", "add", "remove"]
    path: str = Field(min_length=2, max_length=512)
    value: Any = None


class PatchPlan(WireModel):
    action: Literal["patch_plan"]
    patches: list[Patch] = Field(min_length=1)


@dataclass(frozen=True)
class Permission:
    parts: tuple
    op: str


def permissions(data, issues):
    """Use paths from validated diagnostics only. Never traverse a model-supplied pointer."""
    allowed = {}
    if not isinstance(data, dict):
        return allowed
    for issue in issues:
        path = issue.path
        if not path or "<unknown>" in path or path == ("documents",):
            return {}
        node = data
        for part in path[:-1]:
            if ((isinstance(node, dict) and part in node)
                    or (isinstance(node, list) and type(part) is int and 0 <= part < len(node))):
                node = node[part]
            else:
                return {}
        last = path[-1]
        if isinstance(node, dict):
            op = "replace" if last in node else "add"
            if issue.reason in {"extra_forbidden", "unexpected_domain", "reserved_slug"}:
                op = "remove"
        elif isinstance(node, list) and type(last) is int and 0 <= last < len(node):
            op = "replace"
        else:
            return {}
        pointer = "/" + "/".join(map(str, path))
        allowed[pointer] = Permission(path, op)
    # An invalid action may also have invalid children. Only replace the parent.
    return {p: rule for p, rule in allowed.items()
            if not any("/" + "/".join(map(str, rule.parts[:i])) in allowed for i in range(1, len(rule.parts)))}


def apply_patch(data, payload, allowed):
    response = PatchPlan.model_validate(payload)
    result = deepcopy(data)
    seen = set()
    for patch in response.patches:
        rule = allowed.get(patch.path)
        if (not rule or rule.op != patch.op or patch.path in seen
                or ("value" in patch.model_fields_set) != (patch.op != "remove")):
            raise PlanError("规划修正操作未获授权。", [Issue((), "invalid_patch")])
        seen.add(patch.path)
        parent = result
        for part in rule.parts[:-1]:
            parent = parent[part]
        if patch.op == "remove":
            del parent[rule.parts[-1]]
        else:
            parent[rule.parts[-1]] = patch.value
    return result
