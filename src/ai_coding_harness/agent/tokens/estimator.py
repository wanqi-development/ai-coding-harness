"""Estimate serialized model requests locally for shadow comparison."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

from .registry import TokenizerRegistry, TokenizerSelection, registry_for
from .types import TokenEstimate, TokenRoute

_UNSUPPORTED_BLOCKS = {
    "image",
    "image_url",
    "input_image",
    "input_audio",
    "audio",
    "video",
    "input_file",
    "file",
    "document",
    "server_tool_use",
    "web_search_tool_result",
    "web_fetch_tool_result",
    "code_execution_tool_result",
    "search_result",
}


def _unsupported(value: object) -> bool:
    if isinstance(value, list):
        return any(_unsupported(part) for part in value)
    if isinstance(value, dict):
        return (
            str(value.get("type", "")) in _UNSUPPORTED_BLOCKS
            or bool(value.get("audio"))
            or any(key in value for key in ("inlineData", "fileData", "inline_data", "file_data"))
            or any(
                _unsupported(value[key]) for key in ("content", "output", "parts") if key in value
            )
        )
    return False


@dataclass(slots=True)
class RequestParts:
    history: Any
    system: Any
    tools: Any
    schema: Any
    skip_reason: str | None
    # For local templates preserve the exact message order and roles.
    ordered_messages: list | None = field(default=None, repr=False)


def split_request(payload: Mapping, endpoint_type: str) -> RequestParts:
    messages = payload.get("messages", payload.get("input", payload.get("contents")))
    history = messages
    system = payload.get("system", payload.get("instructions", payload.get("systemInstruction")))
    if isinstance(messages, list):
        fixed = []
        history = []
        for item in messages:
            if isinstance(item, dict) and item.get("role") in {"system", "developer"}:
                fixed.append(item)
            else:
                history.append(item)
        if fixed:
            system = [system, *fixed] if system else fixed
    definitions = payload.get("tools") or []
    if not isinstance(definitions, list):
        definitions = [definitions]
    skip_reason = None
    if any(
        not isinstance(tool, dict)
        or (
            tool.get("type") != "function"
            and not (endpoint_type == "anthropic" and "input_schema" in tool)
            and not (endpoint_type == "gemini" and "functionDeclarations" in tool)
        )
        for tool in definitions
    ):
        skip_reason = "unsupported_tool"
    if _unsupported(history) or _unsupported(system):
        skip_reason = "unsupported_content"
    if any(
        payload.get(key)
        for key in ("previous_response_id", "conversation", "cachedContent", "container")
    ):
        skip_reason = "implicit_history"
    tool_options = {
        key: payload[key]
        for key in ("tool_choice", "functions", "function_call", "toolConfig")
        if key in payload
    }
    tools = {"definitions": definitions, **tool_options} if tool_options else definitions
    text = payload.get("text")
    output_config = payload.get("output_config")
    generation = payload.get("generationConfig")
    schema = (
        payload.get("response_format")
        or (text.get("format") if isinstance(text, dict) else None)
        or (output_config.get("format") if isinstance(output_config, dict) else None)
        or (generation.get("responseSchema") if isinstance(generation, dict) else None)
    )
    return RequestParts(
        history,
        system,
        tools,
        schema,
        skip_reason,
        messages if isinstance(messages, list) else None,
    )


class RequestTokenCounter:
    """Reuse encoded fragments while evaluating a single request or its slices."""

    def __init__(self, selection: TokenizerSelection):
        self.selection = selection
        # Instance cache is deliberately local to the decision and bounded.
        self._count_text = lru_cache(maxsize=512)(selection.tokenizer.count)

    def _fragment(self, value: Any) -> int:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return self._count_text(encoded)

    def _section(self, value: Any) -> int:
        if not value:
            return 0
        if isinstance(value, (tuple, list)):
            # Count per item so overlapping history slices reuse tokenization.
            # Separators and array delimiters account for the serialized envelope.
            return sum(self._fragment(item) for item in value) + len(value) + 1
        return self._fragment(value)

    def count_history(self, messages: Sequence[Mapping] | str | None) -> int:
        return self._section(messages)

    def count_overhead(self, parts: RequestParts) -> dict[str, int]:
        return {key: self._section(getattr(parts, key)) for key in ("system", "tools", "schema")}

    def components(
        self, route: TokenRoute, parts: RequestParts, payload: Mapping
    ) -> tuple[dict[str, int], str]:
        counts = {"history": self.count_history(parts.history), **self.count_overhead(parts)}
        renderer = self.selection.tokenizer.render_chat
        method = "serialized-fragments-v1"
        if (
            renderer
            and route.endpoint_type == "chat_completions"
            and parts.ordered_messages
            and not parts.skip_reason
        ):
            extra = payload.get("extra_body") or {}
            options = extra.get("chat_template_kwargs") or {}
            kwargs = (
                {"enable_thinking": options["enable_thinking"]}
                if type(options.get("enable_thinking")) is bool
                else {}
            )
            tools = payload.get("tools") or []
            rendered = renderer(
                messages=parts.ordered_messages,
                tools=tools or None,
                add_generation_prompt=True,
                **kwargs,
            )
            # The rendered prompt already contains history, system and tools.
            # Keep the visible components and record their signed adjustment.
            schema_and_options = counts["schema"]
            if isinstance(parts.tools, dict):
                schema_and_options += self._fragment(
                    {key: value for key, value in parts.tools.items() if key != "definitions"}
                )
            counts["template_adjustment"] = (
                self._count_text(rendered) + schema_and_options - sum(counts.values())
            )
            method = "local-chat-template-v1"
        return counts, method


class TokenEstimator:
    def __init__(self, registry: TokenizerRegistry | None = None):
        self.registry = registry or registry_for()

    def counter(self, route: TokenRoute) -> RequestTokenCounter:
        return RequestTokenCounter(self.registry.select(route))

    def count_history(self, route: TokenRoute, messages: Sequence[Mapping] | str | None) -> int:
        parts = RequestParts(messages, None, None, None, None)
        return self.estimate_request(route, {}, parts=parts).component_tokens["history"]

    def count_overhead(self, route: TokenRoute, parts: RequestParts) -> dict[str, int]:
        parts = replace(parts, history=None, ordered_messages=None)
        components = self.estimate_request(route, {}, parts=parts).component_tokens
        return {key: components[key] for key in ("system", "tools", "schema")}

    def estimate_request(
        self, route: TokenRoute, payload: Mapping, *, parts: RequestParts | None = None
    ) -> TokenEstimate:
        parts = parts or split_request(payload, route.endpoint_type)
        counter = self.counter(route)
        selection = counter.selection
        try:
            counts, method = counter.components(route, parts, payload)
        except Exception:  # noqa: BLE001 - engine-specific failures degrade only this estimate
            fallback = self.registry.fallback(
                selection.family, selection.canonical_model, "tokenizer_error"
            )
            if fallback.tokenizer.id == selection.tokenizer.id:
                fallback = self.registry.characters(selection.family, selection.canonical_model)
            selection = fallback
            try:
                counts, method = RequestTokenCounter(selection).components(route, parts, payload)
            except Exception:  # noqa: BLE001 - last local fallback
                selection = self.registry.characters(selection.family, selection.canonical_model)
                counts, method = RequestTokenCounter(selection).components(route, parts, payload)
        raw = sum(counts.values())
        tokenizer = selection.tokenizer
        reason = selection.fallback_reason
        if (
            not reason
            and selection.family in {"deepseek", "qwen"}
            and route.endpoint_type == "chat_completions"
            and method != "local-chat-template-v1"
            and parts.ordered_messages
            and not parts.skip_reason
        ):
            reason = "chat_template_unavailable"
        return TokenEstimate(
            raw_tokens=raw,
            calibrated_tokens=raw,
            conservative_tokens=raw,
            ratio=1.0,
            margin=0.0,
            sample_count=0,
            confidence="low" if reason or parts.skip_reason else "medium",
            tokenizer_id=tokenizer.id,
            tokenizer_version=tokenizer.version,
            counting_version=method,
            coverage="partial" if parts.skip_reason else "complete",
            fallback_reason=reason,
            model_family=selection.family,
            canonical_model=selection.canonical_model,
            calibration_key=(
                route.gateway_id,
                route.endpoint_type,
                selection.canonical_model,
                tokenizer.id,
                tokenizer.version,
                method,
            ),
            component_tokens=counts,
        )
