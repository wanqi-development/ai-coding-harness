"""Isolate historical model reasoning across provider protocols.

Reasoning is useful as a live UI stream, but it has no portable meaning across
models or protocols. A later request may be served by a different provider, so
replaying ``reasoning_content``, Responses reasoning items, or Anthropic
``thinking`` blocks can either be rejected or leak an unrelated model's
internal state. DeepSeek Chat Completions is an exception for its own tagged
``reasoning_content``; other reasoning remains private to the current response.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage

_REASONING_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "reasoning_details",
        "thinking",
    }
)
DEEPSEEK_REASONING_SOURCE = "harness_deepseek_reasoning"


def _is_reasoning_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    block_type = str(block.get("type") or "").strip().lower().replace("_", "-")
    return (
        block_type.startswith("reasoning")
        or block_type in {"thinking", "redacted-thinking"}
    )


def _without_reasoning(message: AIMessage, *, keep_deepseek: bool) -> AIMessage | None:
    kwargs = dict(message.additional_kwargs)
    preserve = (
        keep_deepseek
        and message.response_metadata.get(DEEPSEEK_REASONING_SOURCE) is True
        and isinstance(kwargs.get("reasoning_content"), str)
    )
    removed_keys = [
        key
        for key in kwargs
        if str(key).strip().lower() in _REASONING_KEYS
        and not (preserve and key == "reasoning_content")
    ]
    for key in removed_keys:
        kwargs.pop(key, None)

    metadata = {
        key: value for key, value in message.response_metadata.items()
        if str(key).strip().lower() not in _REASONING_KEYS
        and (key != DEEPSEEK_REASONING_SOURCE or preserve)
    }
    content = message.content
    changed = bool(removed_keys) or metadata != message.response_metadata
    if isinstance(content, list):
        filtered = [block for block in content if not _is_reasoning_block(block)]
        if len(filtered) != len(content):
            content = filtered
            changed = True
    if not changed:
        return None

    return message.model_copy(
        update={
            "content": content,
            "additional_kwargs": kwargs,
            "response_metadata": metadata,
        }
    )


def strip_reasoning_history(
    messages: Sequence[BaseMessage], *, keep_deepseek: bool = False,
) -> list[BaseMessage] | None:
    """Return a sanitized request list, or ``None`` when nothing needs removal.

    Only ``AIMessage`` instances are candidates: system, human, and tool
    messages never carry historical reasoning. Tool-call payloads and response
    text remain byte-for-byte intact, preserving tool-call/output pairing.
    """
    cleaned: list[BaseMessage] = []
    changed = False
    for message in messages:
        replacement = (
            _without_reasoning(message, keep_deepseek=keep_deepseek)
            if isinstance(message, AIMessage) else None
        )
        cleaned.append(replacement if replacement is not None else message)
        changed = changed or replacement is not None
    return cleaned if changed else None
