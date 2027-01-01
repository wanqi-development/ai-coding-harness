"""Bounded failure labels for the refresh log. Never format provider or validation messages."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import get_args

from pydantic import BaseModel, Field, ValidationError
from pydantic_core import ErrorType

_FIELDS = frozenset({
    "profile", "directory", "overview", "modules", "domains", "engineering", "evidence", "summary", "slug", "source_paths",
    "tech_stack", "startup", "test_build", "conventions", "project_url", "label", "number",
    "action", "path", "start_line", "end_line", "query", "limit",
    "documents", "kind", "title", "domain", "content", "paths", "delete", "upsert",
})
_ERRORS = frozenset(get_args(ErrorType))
_FINISH = frozenset({"stop", "length", "max_tokens", "end_turn", "content_filter", "tool_calls"})
_GROUPS = frozenset({"foundation", "business", "engineering"})
_STEPS = frozenset({"summarize", "outline", "prepare", "request", "parse", "validate", "merge",
                    "decode", "schema", "identity", "content", "evidence", "explore", "correction"})
_DOCUMENT_KINDS = frozenset({
    "profile", "directory", "architecture", "domain", "feature", "contract", "operation", "gaps", "risks",
})
_RULES = frozenset({
    "binary_file_excluded", "generated_file_excluded", "invalid_utf8", "empty_file", "file_excluded",
    "object_mismatch", "invalid_read_summary", "sensitive_query", "snapshot_read_failed",
    "invalid_read_path", "directory_unavailable", "file_unavailable",
    "duplicate_key", "missing_number", "unexpected_number", "unknown_profile_label",
    "field_too_long", "missing_profile_fields", "unprovided_source",
    "unknown_source", "sensitive_summary", "duplicate_slug", "sensitive_slug",
    "evidence_too_large", "summary_not_reduced", "input_budget_exceeded",
    "read_budget_exceeded", "output_truncated",
    "group_budget_exceeded", "unassigned_kind", "sensitive_document", "missing_slug",
    "unexpected_slug", "duplicate_document", "reserved_slug", "missing_required_document",
    "missing_architecture_overview", "missing_architecture_modules", "unexpected_domain",
    "missing_domain", "unknown_feature_domain", "directory_too_long",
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
    group: str = "-"
    document_kind: str = "-"
    numbers: tuple[str, ...] = ()
    number: str = "-"

    def observe(self, reply):
        metadata = getattr(reply, "response_metadata", None)
        if isinstance(metadata, dict):
            reason = metadata.get("finish_reason") or metadata.get("stop_reason")
            if type(reason) is str and reason in _FINISH:
                self.finish = reason

    def observe_invalid_document(self, error: ValidationError, response: str, fixed):
        # Only on parse failure. Never retain the response or an unrecognized model-supplied kind.
        with suppress(ValueError, IndexError, KeyError, TypeError, RecursionError):
            first = error.errors(include_input=False, include_context=False, include_url=False)[0]
            if first["type"] == "json_invalid":
                return
            section, *path = first["loc"]
            if section in fixed:
                self.document_kind = fixed[section][0]
                return
            index = path[0] if path else None
            if section == "documents" and type(index) is int and index >= 0:
                kind = json.loads(response)["documents"][index]["kind"]
                if type(kind) is str and kind in _DOCUMENT_KINDS:
                    self.document_kind = kind


@contextmanager
def response_step(step, *, group="-"):
    # Keep metadata local to the failing parallel call. Preserve the original exception and type.
    info = ResponseInfo(step, group=group)
    try:
        yield info
    except Exception as exc:
        with suppress(AttributeError, TypeError):
            exc._memory_response = info
        raise


class MemoryRuleError(ValueError):
    def __init__(self, message, reason, *location, document_kind="-", expected=None, actual=None):
        super().__init__(message)
        self.reason = reason
        self.location = location
        self.document_kind = document_kind
        self.expected = expected
        self.actual = actual


class PlanFailure(BaseModel):
    attempts: int = Field(ge=0, le=2)
    status: str
    errors: list[dict[str, str | int | bool]]


def failure_fields(exc: BaseException) -> dict[str, str | int]:
    """Return only internal labels and indices, even for unexpected exception types."""
    kind = next((cls.__name__ for cls in type(exc).__mro__ if cls.__name__ in _EXCEPTIONS), "Exception")
    info = getattr(exc, "_memory_response", None)
    step = info.step if isinstance(info, ResponseInfo) and info.step in _STEPS else "-"
    finish = info.finish if isinstance(info, ResponseInfo) and info.finish in _FINISH else "-"
    group = info.group if isinstance(info, ResponseInfo) and info.group in _GROUPS else "-"
    document = info.document_kind if isinstance(info, ResponseInfo) else "-"
    numbers = info.numbers if isinstance(info, ResponseInfo) else ()
    number = info.number if isinstance(info, ResponseInfo) else "-"
    location, reason, count = "-", "exception", 1
    metrics = {}
    if isinstance(exc, json.JSONDecodeError):
        reason = "invalid_json"
        metrics = {"line": exc.lineno, "column": exc.colno}
    if isinstance(exc, ValidationError):
        kind = "ValidationError"
        count = exc.error_count()
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        if errors:
            first = errors[0]
            reason = first["type"] if first["type"] in _ERRORS else "validation_error"
            parts = first["loc"]
            if parts and parts[0] in numbers:
                number, *parts = parts
            location = _location(parts)
            if reason in {"string_too_long", "too_long"} and numbers:
                detail = exc.errors(include_url=False)[0]
                limit = detail.get("ctx", {}).get("max_length")
                value = detail.get("input")
                if type(limit) is int and type(value) in (list, str):
                    metrics = {"expected_max": limit, "actual_length": len(value)}
            if step in {"decode", "validate"} and group == "-":
                step = "schema"
    elif isinstance(exc, MemoryRuleError):
        kind = "MemoryRuleError"
        if len(exc.location) >= 2 and exc.location[0] == "documents":
            index = exc.location[1]
            if type(index) is int and 0 <= index < len(numbers):
                number = numbers[index]
        location = _location(exc.location)
        if type(exc.expected) is int and type(exc.actual) is int:
            if exc.reason == "field_too_long":
                metrics = {"expected_max": exc.expected, "actual_length": exc.actual}
            else:
                metrics = {"expected_count": exc.expected, "actual_count": exc.actual}
        reason = exc.reason if exc.reason in _RULES else "rule_violation"
        document = exc.document_kind
    if type(document) is not str or document not in _DOCUMENT_KINDS:
        document = "-"
    failure = getattr(exc, "_plan_failure", None)
    if isinstance(failure, PlanFailure) and failure.errors:
        first = failure.errors[0]
        location, reason, count = first["field"], first["reason"], len(failure.errors)
        metrics = {k: v for k, v in first.items() if k not in {"field", "reason"}}
    fields = {
        "error_type": kind, "failure_step": step, "field": location, "reason": reason,
        "error_count": count, "finish_reason": finish,
    }
    if group != "-" or step == "merge":
        fields.update(group=group, document_kind=document)
    if number in numbers and re.fullmatch(r"D[0-9]{3}", number):
        fields["document"] = number
    return fields | metrics


def failure_detail(exc: BaseException) -> str:
    return "".join(f" {key}={value}" for key, value in failure_fields(exc).items())
