"""Apply only explicitly authorized planning corrections, on a private copy."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field, TypeAdapter, ValidationError

from .memory_plan import Slug
from .memory_plan_errors import Issue, PlanError
from .memory_protocol import WireModel

_SLUG = TypeAdapter(Slug)


def _valid_slug(key):
    try:
        _SLUG.validate_python(key)
    except ValidationError:
        return False
    return True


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
    rename: bool = False


def permissions(data, issues):
    """Use paths from validated diagnostics only. Never traverse a model-supplied pointer."""
    allowed = {}
    if not isinstance(data, dict):
        return allowed
    groups = {i.path[:2] for i in issues
              if i.metrics.get("invalid_key") and i.path[:1] == ("documents",) and len(i.path) == 3}
    for issue in issues:
        rename = issue.path[:2] in groups
        path = issue.path[:2] if rename else issue.path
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
        if pointer not in allowed or op == "remove":
            allowed[pointer] = Permission(path, op, rename)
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
        if rule.rename:
            old = parent[rule.parts[-1]]
            if (not isinstance(patch.value, dict) or len(old) != len(patch.value)
                    or any(patch.value.get(k) != v for k, v in old.items() if _valid_slug(k))):
                raise PlanError("修正标识时不能改写其他文档。", [Issue((), "invalid_patch")])
        if patch.op == "remove":
            del parent[rule.parts[-1]]
        else:
            parent[rule.parts[-1]] = patch.value
    return result
