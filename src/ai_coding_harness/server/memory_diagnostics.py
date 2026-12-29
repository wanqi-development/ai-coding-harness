"""Bounded failure labels for the refresh log. Never format provider or validation messages."""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import get_args

from pydantic import ValidationError
from pydantic_core import ErrorType

_FIELDS = frozenset({
    "modules", "domains", "engineering", "evidence", "summary", "slug", "source_paths",
    "documents", "kind", "title", "domain", "content", "paths", "delete", "upsert",
})
_ERRORS = frozenset(get_args(ErrorType))
_FINISH = frozenset({"stop", "length", "max_tokens", "end_turn", "content_filter", "tool_calls"})
_RULES = frozenset({
    "unknown_source", "sensitive_summary", "duplicate_slug", "sensitive_slug",
    "evidence_too_large", "summary_not_reduced", "input_budget_exceeded",
})
_EXCEPTIONS = frozenset({
    "ValueError", "TypeError", "KeyError", "IndexError", "AttributeError", "RuntimeError",
    "TimeoutError", "ConnectionError", "OSError", "JSONDecodeError", "UnicodeDecodeError",
    "APIConnectionError", "APITimeoutError", "APIStatusError", "RateLimitError", "BadRequestError",
    "AuthenticationError", "PermissionDeniedError", "InternalServerError", "ModelError",
    "ReadTimeout", "ConnectTimeout", "ConnectError", "RemoteProtocolError", "CancelledError",
})


def _location(parts):
    # extra_forbidden locations may contain arbitrary model-generated keys.
    path = ""
    for part in parts[:6]:
        if type(part) is int and 0 <= part < 10000:
            path += f"[{part}]"
        elif part in _FIELDS:
            path += ("." if path else "") + part
        else:
            return (path + "." if path else "") + "<unknown>"
    return path or "$"


@dataclass(slots=True)
class ResponseInfo:
    step: str
    finish: str = "-"

    def observe(self, reply):
        metadata = getattr(reply, "response_metadata", None)
        if isinstance(metadata, dict):
            reason = metadata.get("finish_reason") or metadata.get("stop_reason")
            if type(reason) is str and reason in _FINISH:
                self.finish = reason


@contextmanager
def response_step(step):
    # Keep metadata local to the failing parallel call. Preserve the original exception and type.
    info = ResponseInfo(step)
    try:
        yield info
    except Exception as exc:
        with suppress(AttributeError, TypeError):
            exc._memory_response = info
        raise


class MemoryRuleError(ValueError):
    def __init__(self, message, reason, *location):
        super().__init__(message)
        self.reason = reason
        self.location = location


def failure_detail(exc: BaseException) -> str:
    """Return only internal labels and indices, even for unexpected exception types."""
    kind = next((cls.__name__ for cls in type(exc).__mro__ if cls.__name__ in _EXCEPTIONS), "Exception")
    info = getattr(exc, "_memory_response", None)
    step = info.step if isinstance(info, ResponseInfo) and info.step in ("summarize", "outline") else "-"
    finish = info.finish if isinstance(info, ResponseInfo) and info.finish in _FINISH else "-"
    location, reason, count = "-", "exception", 1
    if isinstance(exc, ValidationError):
        kind = "ValidationError"
        count = exc.error_count()
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        if errors:
            first = errors[0]
            reason = first["type"] if first["type"] in _ERRORS else "validation_error"
            location = _location(first["loc"])
    elif isinstance(exc, MemoryRuleError):
        kind = "MemoryRuleError"
        location = _location(exc.location)
        reason = exc.reason if exc.reason in _RULES else "rule_violation"
    return (
        f" error_type={kind} failure_step={step} field={location} reason={reason}"
        f" error_count={count} finish_reason={finish}"
    )
