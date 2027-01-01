"""Per-turn tool budget, replay tracking and loop detection shared across agents."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: 中止这一轮时写进记录正文的标记（与「〔已由用户终止〕」同一位置、同一口径）。
LOOP_ABORT_MARKER = "〔已中止：同一工具重复调用〕"

#: 中断记录 ``extra`` 里区分「哪条路中止的」。
ABORT_REASON = "repeated_tool"
TOOL_BUDGET_ABORT_REASON = "tool_budget"


def _call_key(args: Any) -> str:
    """把入参压成一个可比较的字符串。"""
    payload = dict(args) if isinstance(args, Mapping) else {"__args__": args}
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=repr)
    except (TypeError, ValueError):
        return repr(payload)


class TurnStop(Exception):
    """由运行守卫抛出，service 层收下并补一条中断记录。"""

    def __init__(self, marker: str, extra: Mapping[str, Any] | None = None) -> None:
        super().__init__(marker)
        self.marker = marker
        self.extra: dict[str, Any] = dict(extra or {})


@dataclass(slots=True)
class GuardState:
    tool_attempts: int = 0
    tool_attempt_ids: set[str] = field(default_factory=set)
    repeat_call_ids: set[str] = field(default_factory=set)
    tool_budget_notified: set[str] = field(default_factory=set)
    validation_version: str = ""
    last_validation: str | None = None
    aborted: TurnStop | None = None
    _counts: dict[str, int] = field(default_factory=dict)
    _replaying_attempts: set[str] = field(default_factory=set)
    _replaying_calls: set[str] = field(default_factory=set)

    def note_attempt(self, agent: str, call_id: str | None) -> bool:
        """Charge a request before policy checks, except once on checkpoint replay."""
        if self.aborted:
            raise self.aborted
        if call_id:
            key = f"{agent}:{call_id}"
            if key in self._replaying_attempts:
                self._replaying_attempts.remove(key)
                return False
            self.tool_attempt_ids.add(key)
        self.tool_attempts += 1
        return True

    def should_notify(self, agent: str, warning: int) -> bool:
        if self.aborted:
            raise self.aborted
        if not warning or self.tool_attempts < warning or agent in self.tool_budget_notified:
            return False
        self.tool_budget_notified.add(agent)
        return True

    def checkpoint(self) -> dict[str, Any]:
        return {
            "tool_attempts": self.tool_attempts,
            "tool_attempt_ids": sorted(self.tool_attempt_ids),
            "repeat_call_ids": sorted(self.repeat_call_ids),
            "tool_budget_notified": sorted(self.tool_budget_notified),
            "counts": dict(self._counts),
            "last_validation": self.last_validation,
            "validation_version": self.validation_version,
        }

    @classmethod
    def restore(cls, saved: Mapping[str, Any]) -> GuardState:
        attempts = set(saved.get("tool_attempt_ids", ()))
        calls = set(saved.get("repeat_call_ids", ()))
        # Older checkpoints used NUL-delimited keys.
        counts = {
            json.dumps(key.split("\x00", 3)) if "\x00" in key else key: count
            for key, count in saved.get("counts", {}).items()
        }
        return cls(
            tool_attempts=saved.get("tool_attempts", 0),
            tool_attempt_ids=attempts,
            repeat_call_ids=calls,
            _replaying_attempts=attempts.copy(),
            _replaying_calls=calls.copy(),
            tool_budget_notified=set(saved.get("tool_budget_notified", ())),
            validation_version=saved.get("validation_version", ""),
            last_validation=saved.get("last_validation"),
            _counts=counts,
        )

    def note_call(
        self, name: str, args: Any, agent: str = "", *, call_id: str | None = None, input_version: str = "",
    ) -> int:
        """记一次调用，返回它是本轮的第几次（1 起算）。"""
        if self.aborted:
            raise self.aborted
        if call_id:
            repeat_key = f"{agent}:{call_id}"
            if repeat_key in self._replaying_calls:
                self._replaying_calls.remove(repeat_key)
                return 0
            self.repeat_call_ids.add(repeat_key)
        # The key is stored in PostgreSQL JSONB when the turn pauses.
        key = json.dumps([agent, name, input_version, _call_key(args)])
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        return count

    def abort(self, name: str, count: int) -> TurnStop:
        """记下中止并返回异常对象，由守卫抛出。"""
        if name == "get_user_preferences":
            return self._stop(
                f"〔已中止：本轮第 {count} 次无效偏好查询，未读取新章节〕",
                {"aborted": ABORT_REASON, "tool": name, "repeats": count, "reason": "no_new_preference"},
            )
        return self._stop(
            LOOP_ABORT_MARKER, {"aborted": ABORT_REASON, "tool": name, "repeats": count},
        )

    def abort_tool_budget(self, name: str, limit: int) -> TurnStop:
        return self._stop(
            f"〔已中止：本轮工具请求超过 {limit} 次〕",
            {
                "aborted": TOOL_BUDGET_ABORT_REASON,
                "tool": name,
                "tool_attempts": self.tool_attempts,
                "tool_limit": limit,
            },
        )

    def _stop(self, marker: str, extra: dict[str, Any]) -> TurnStop:
        if self.aborted is None:
            if self.last_validation:
                marker += f"\n最后一次实际验证：{self.last_validation}"
                extra["last_validation"] = self.last_validation
            self.aborted = TurnStop(marker, extra)
        return self.aborted
