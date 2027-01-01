"""Turn-local delegation identities. Runtime aliases are rebuilt on every execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def merge_delegations(left: dict | None, right: dict | None) -> dict:
    """Merge sibling tool writes without carrying relationships across logical runs."""
    left, right = left or {}, right or {}
    if not right:
        return left
    if left.get("run_id") != right.get("run_id"):
        return right
    return {"run_id": right["run_id"], "calls": {**left.get("calls", {}), **right.get("calls", {})}}


@dataclass(slots=True)
class TodoBindings:
    run_id: str = ""
    calls: dict[str, dict[str, str]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)

    def bind(self, run_id: str, task_id: str, call_id: str, parent: str, role: str) -> None:
        if self.run_id != run_id:
            self.run_id, self.calls, self.aliases = run_id, {}, {}
        self.calls[call_id] = {"parent_todo_id": parent, "role": role}
        self.aliases = {key: value for key, value in self.aliases.items() if value != call_id}
        if task_id:
            self.aliases[task_id] = call_id

    def checkpoint(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "calls": {key: dict(value) for key, value in self.calls.items()}}

    @classmethod
    def restore(cls, saved: dict | None) -> TodoBindings:
        saved = saved or {}
        return cls(str(saved.get("run_id") or ""),
                   {key: dict(value) for key, value in saved.get("calls", {}).items()})
