"""Budgeted, chronological working-context generation without conversation trimming."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from ai_coding_harness.agent.middleware.summary_fragments import SourceDocument
from ai_coding_harness.agent.middleware.summary_hierarchy import SummaryTree
from ai_coding_harness.agent.reasoning_history import strip_reasoning_history
from ai_coding_harness.safety.redact import REDACTED, redact
from ai_coding_harness.tools.context import get_redact_terms


@dataclass(frozen=True)
class SummaryInputs:
    original_task: str = ""
    previous_working_context: str = ""
    records: list[dict[str, Any]] = field(default_factory=list)


_inputs: ContextVar[SummaryInputs | None] = ContextVar("summary_inputs", default=None)

_SECRET_KEYS = frozenset({
    "execution_token", "access_token", "refresh_token", "api_key", "secret", "password",
    "passwd", "authorization", "cookie", "client_secret", "token",
})


def sanitize(value: Any) -> Any:
    """Redact complete fields before JSON escaping or splitting can hide a credential."""
    if isinstance(value, dict):
        return {
            key: REDACTED if str(key).lower().replace("-", "_") in _SECRET_KEYS else sanitize(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                structured = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                return json.dumps(sanitize(structured), ensure_ascii=False, default=str)
        return redact(value, get_redact_terms())
    return value


@contextmanager
def summary_inputs(inputs: SummaryInputs):
    """Keep per-invocation inputs isolated across concurrently running subagents."""
    token = _inputs.set(inputs)
    try:
        yield
    finally:
        _inputs.reset(token)


def original_task(messages: list[Any]) -> str:
    for message in messages:
        if isinstance(message, HumanMessage) and message.additional_kwargs.get("lc_source") != "summarization":
            return message.text
    return ""


class WorkingContextSummarizer:
    """Prepare sanitized history for independent extraction and ordered reduction."""

    def __init__(
        self, *, model: Any, prompt: str, counter: Callable, input_limit: int,
        output_tokens: int, audit: Callable[..., None] | None = None,
        concurrency: int = 2,
    ) -> None:
        self.tree = SummaryTree(
            model=model, prompt=prompt, counter=counter, input_limit=input_limit,
            output_tokens=output_tokens, clean=sanitize, audit=audit, concurrency=concurrency,
        )

    async def summarize(self, messages: list[Any]) -> str:
        cleaned = strip_reasoning_history(messages)
        messages = cleaned if cleaned is not None else messages
        if not messages:
            raise ValueError("No history to compact")
        inputs = _inputs.get() or SummaryInputs(original_task=original_task(messages))
        messages = [m for m in messages if m.additional_kwargs.get("lc_source") != "summarization"]
        records = []
        for message in messages:
            record = {
                "source": "Execution History", "role": message.type,
                "message_id": message.id, "name": message.name, "content": message.content,
            }
            if isinstance(message, AIMessage) and message.tool_calls:
                record["tool_calls"] = message.tool_calls
            if getattr(message, "tool_call_id", None):
                record["tool_call_id"] = message.tool_call_id
                record["status"] = message.status
            records.append(record)
        records.extend(inputs.records)
        document = SourceDocument.build(messages, [sanitize(record) for record in records])
        source = document.text
        if not source:
            raise ValueError("No new source information to compact")
        task, previous = sanitize(inputs.original_task), sanitize(inputs.previous_working_context)
        return await self.tree.run(document, task, previous)
