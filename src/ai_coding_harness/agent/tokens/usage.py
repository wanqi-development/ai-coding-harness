"""Normalize usage before LangChain combines streamed messages."""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NormalizedUsage:
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int
    reasoning_output_tokens: int
    server_tool_prompt_tokens: int
    source: str


def _count(data: Mapping, key: str) -> int | None:
    value = data.get(key)
    return value if type(value) is int and value >= 0 else None


def _details(data: Mapping, key: str) -> Mapping:
    value = data.get(key)
    return value if isinstance(value, Mapping) else {}


def normalize_usage(data: Mapping, source: str) -> NormalizedUsage:
    """Use one usage representation. Cached input is generally a subset of the total."""
    cached = reasoning = server_tools = 0
    if source == "chat_completions":
        inputs, outputs = _count(data, "prompt_tokens"), _count(data, "completion_tokens")
        cached = _count(_details(data, "prompt_tokens_details"), "cached_tokens") or (
            _count(data, "prompt_cache_hit_tokens") or 0
        )
        reasoning = _count(_details(data, "completion_tokens_details"), "reasoning_tokens") or 0
    elif source == "gemini":
        inputs, outputs = _count(data, "promptTokenCount"), _count(data, "candidatesTokenCount")
        cached = _count(data, "cachedContentTokenCount") or 0
        reasoning = _count(data, "thoughtsTokenCount") or 0
        server_tools = _count(data, "toolUsePromptTokenCount") or 0
    elif source == "anthropic":
        inputs, outputs = _count(data, "input_tokens"), _count(data, "output_tokens")
        cached = _count(data, "cache_read_input_tokens") or 0
        if inputs is not None:
            inputs += cached + (_count(data, "cache_creation_input_tokens") or 0)
        server_tools = sum(
            value for value in _details(data, "server_tool_use").values() if type(value) is int
        )
    elif source in {"responses", "dashscope", "langchain"}:
        inputs, outputs = _count(data, "input_tokens"), _count(data, "output_tokens")
        details = _details(
            data, "input_token_details" if source == "langchain" else "input_tokens_details"
        )
        cached = _count(details, "cache_read" if source == "langchain" else "cached_tokens") or 0
        output_details = _details(
            data, "output_token_details" if source == "langchain" else "output_tokens_details"
        )
        reasoning = (
            _count(output_details, "reasoning" if source == "langchain" else "reasoning_tokens")
            or 0
        )
        server_tools = _count(data, "server_tool_prompt_tokens") or 0
    else:
        inputs = outputs = None
    return NormalizedUsage(inputs, outputs, cached, reasoning, server_tools, source)


class StreamUsage:
    """Observe reported counts without changing the chunks returned to the agent."""

    def __init__(self, *, incremental: bool = False) -> None:
        self.incremental = incremental
        self.chunks = 0
        self.input_sum = 0
        self.final: NormalizedUsage | None = None
        self._latest: NormalizedUsage | None = None

    def observe(self, usage: NormalizedUsage, *, terminal: bool) -> None:
        self.chunks += 1
        self.input_sum += usage.input_tokens or 0
        if self.incremental and self._latest is not None:
            prev = self._latest
            usage = NormalizedUsage(
                self.input_sum
                if prev.input_tokens is not None or usage.input_tokens is not None
                else None,
                (prev.output_tokens or 0) + (usage.output_tokens or 0),
                prev.cached_input_tokens + usage.cached_input_tokens,
                prev.reasoning_output_tokens + usage.reasoning_output_tokens,
                prev.server_tool_prompt_tokens + usage.server_tool_prompt_tokens,
                usage.source,
            )
        self._latest = usage
        if terminal:
            self.final = usage
