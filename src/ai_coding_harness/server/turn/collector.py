"""Collect LangGraph v3 output without doing business I/O or sending SSE."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from ai_coding_harness.core.stream import (
    RUN_EVENT_KIND,
    TASK_TOOL,
    TODO_EVENT_KIND,
    ToolNames,
    V3Translator,
    call_id_of,
    event_name,
    is_internal_call,
    method_of,
    namespace_of,
    parent_run_id_of,
    payload_of,
    run_id_of,
    subagent_name,
    text_of_content,
)
from ai_coding_harness.observability.run_log import AgentRunLog
from ai_coding_harness.safety.redact import redact

from .common import _redacted_parts, _redacted_todos

_RUN_TEXT_LIMIT = 8_000


def redact_run_payload(value: Any, terms: tuple[str, ...]) -> Any:
    """Limit and redact individual strings in a run trace."""
    if isinstance(value, str):
        text = redact(value, terms)
        return text[:_RUN_TEXT_LIMIT] + ("…（已截断）" if len(text) > _RUN_TEXT_LIMIT else "")
    if isinstance(value, list):
        return [redact_run_payload(item, terms) for item in value[:200]]
    if isinstance(value, dict):
        return {str(key): redact_run_payload(item, terms) for key, item in value.items()}
    return value


def _add_run_ids(frame: dict[str, Any], run_id: Any, parent_run_id: Any) -> dict[str, Any]:
    if run_id:
        frame["run_id"] = str(run_id)
    if parent_run_id:
        frame["parent_run_id"] = str(parent_run_id)
    return frame


class StreamSignal(Enum):
    USAGE_CHANGED = auto()


@dataclass(frozen=True, slots=True)
class ToolFinished:
    name: str | None


@dataclass(frozen=True, slots=True)
class TurnStreamResult:
    text: str
    progress: list[str]
    parts: list[dict]
    run_events: list[dict]

    def record_parts(self, text: str, terms: tuple[str, ...]) -> list[dict]:
        todos = [part for part in self.parts if part["kind"] == "todos"]
        if not (todos or self.run_events or self.progress):
            return []
        parts = _redacted_parts(
            [
                *({"kind": "progress_text", "content": item} for item in self.progress),
                *([{"kind": "text", "content": text}] if text else []),
                *todos,
            ],
            terms,
        )
        if self.run_events:
            parts.append({"kind": "handoff", "events": self.run_events})
        return parts


class TurnStreamCollector:
    """Own the transient state shared by event translation, output and continuation."""

    def __init__(
        self,
        *,
        terms: tuple[str, ...],
        allow_todos: bool,
        show_progress: bool,
        saved: Mapping[str, Any] | None = None,
        run_id: str = "",
    ) -> None:
        saved = saved or {}
        self._terms = terms
        self._show_progress = show_progress
        self._draft: list[str] = []
        self._progress: list[str] = []
        self._text = saved.get("text", "")
        self._run_events = list(saved.get("run_events", []))
        self.run_log = AgentRunLog()
        self.run_log.merge_usage(saved.get("usage", {}), restore_delegate=True)
        self._translator = V3Translator(allow_todos=allow_todos, run_id=run_id)
        for part in saved.get("parts", []):
            if part["kind"] == "text":
                self._translator.parts.add_text(part["content"])
            elif part["kind"] == "progress_text":
                self._progress.append(part["content"])
            elif part["kind"] == "todos":
                self._translator.parts.set_todos(part["items"])
        self._translator.restore(saved.get("todo_state") or {})
        self._names = ToolNames()
        self._delegated: dict[str, str] = {}

    def workspace_notice(self, message: str) -> str:
        safe = redact(message, self._terms)
        self._progress.append(safe)
        return safe

    def feed(self, event: dict) -> Iterator[dict | StreamSignal | ToolFinished]:
        method = method_of(event)
        if method == "messages":
            yield from self._on_message(event)
        elif method == "tools":
            yield from self._on_tool(event)
        elif method == "custom":
            payload = payload_of(event)
            if isinstance(payload, dict) and payload.get("kind") == TODO_EVENT_KIND:
                for part in self._translator.feed(event):
                    yield {"type": "todos", "items": _redacted_todos(part["items"], self._terms)}
            elif isinstance(payload, dict) and payload.get("kind") == RUN_EVENT_KIND:
                safe_run = redact_run_payload(payload, self._terms)
                if not (
                    safe_run.get("node_kind") == "model"
                    and (safe_run.get("data") or {}).get("part") == "reasoning"
                ):
                    self._run_events.append(safe_run)
                yield {"type": "run", "run": safe_run}

    def _on_message(self, event: dict) -> Iterator[dict | StreamSignal]:
        self.run_log.on_message(event)
        name = event_name(event)
        if name == "message-start" and not namespace_of(event) and not is_internal_call(event):
            self.close_draft()
        if name == "message-finish":
            yield StreamSignal.USAGE_CHANGED
        for part in self._translator.feed(event):
            if part["type"] == "ai":
                self._draft.append(part["content"])
                if self._show_progress:
                    yield _add_run_ids(
                        {"type": "progress_text", "content": redact(part["content"], self._terms)},
                        part.get("run_id"),
                        part.get("parent_run_id"),
                    )
            elif part["type"] == "reasoning":
                # Reasoning is replayable from the run buffer, but not persisted as output.
                thought = redact(part["content"], self._terms)
                if thought:
                    yield _add_run_ids(
                        {
                            "type": "reasoning",
                            "content": thought,
                            "agent": part.get("agent") or "main",
                        },
                        part.get("run_id"),
                        part.get("parent_run_id"),
                    )
            else:
                yield {"type": "todos", "items": _redacted_todos(part["items"], self._terms)}

    def _on_tool(self, event: dict) -> Iterator[dict | StreamSignal | ToolFinished]:
        name = event_name(event)
        if name not in {"tool-started", "tool-finished"}:
            return
        call_id = call_id_of(event)
        payload = payload_of(event) or {}
        if name == "tool-started":
            if not namespace_of(event):
                self.close_draft()
            self._translator.note_delegation(event)
            called = self._names.remember(event)
            content = ""
            role = subagent_name(payload.get("input")) if called == TASK_TOOL else ""
            if role:
                self._delegated[call_id] = role
        else:
            called = self._names.resolve(event)
            content = redact(str(payload.get("output", "")), self._terms)[:500]
            role = self._delegated.pop(call_id, "")
        frame = _add_run_ids(
            {"type": "tool", "name": called, "content": content},
            run_id_of(event) or call_id,
            parent_run_id_of(event),
        )
        if role:
            frame["agent"] = role
        yield frame
        if name == "tool-finished":
            yield StreamSignal.USAGE_CHANGED
            yield ToolFinished(called)

    def close_draft(self) -> None:
        if self._draft:
            self._progress.append("".join(self._draft))
            self._draft.clear()

    def finish(self, values: Mapping[str, Any] | None, *, events_only: bool = False) -> None:
        draft = "".join(self._draft)
        if events_only:
            self._text = draft
        else:
            messages = (values or {}).get("messages") or []
            last = messages[-1] if messages else None
            if getattr(last, "type", None) == "ai" and not getattr(last, "tool_calls", None):
                self._text = text_of_content(last.content)
        if draft.strip() != self._text.strip():
            self.close_draft()
        self._draft.clear()
        self._text = redact(self._text, self._terms)

    def todo_checkpoint(self) -> dict:
        return self._translator.checkpoint(terms=self._terms)

    def snapshot(self, *, include_draft: bool = False) -> TurnStreamResult:
        return TurnStreamResult(
            self._text or (redact("".join(self._draft), self._terms) if include_draft else ""),
            list(self._progress),
            self._translator.parts.data,
            list(self._run_events),
        )
