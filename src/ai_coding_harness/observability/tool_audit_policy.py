"""Retention rules for tool evidence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Protocol

from langchain_core.messages import ToolMessage
from langgraph.types import Command

from ai_coding_harness.backends.user_preferences import valid_preference_key
from ai_coding_harness.observability.execution_audit import sanitize

_PREVIEW_CHARS = 800


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _preview(value: Any) -> dict[str, Any]:
    s = _text(value)
    return {"preview": s[:_PREVIEW_CHARS], "chars": len(s), "truncated": len(s) > _PREVIEW_CHARS}


def _fields(value: Any, *keys: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        key: item if not isinstance(item, str) else item[:_PREVIEW_CHARS]
        for key in keys
        if (item := value.get(key)) is not None
    }


def _read_metadata(value: Any) -> dict[str, Any]:
    s = _text(value)
    return {"chars": len(s), "lines": len(s.splitlines())}


def _plan_step(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return _preview(value)
    return _fields(value, "plan_id", "step_id", "status")


@dataclass(frozen=True)
class ToolResult:
    content: Any
    update: dict[str, Any]


class ToolAuditPolicy(Protocol):
    keep_full: bool

    def capture_input(self, args: Any) -> dict[str, Any]: ...
    def capture_output(self, result: ToolResult) -> Any: ...
    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]: ...
    def classify(self, output: Any, metadata: dict[str, Any]) -> str: ...


class DefaultAuditPolicy:
    keep_full = False
    input_keys: tuple[str, ...] = ()

    def capture_input(self, args: Any) -> dict[str, Any]:
        return _fields(args, *self.input_keys)

    def capture_output(self, result: ToolResult) -> Any:
        return result.content

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        return {}

    def classify(self, output: Any, metadata: dict[str, Any]) -> str:
        return "success"


class PreferenceAuditPolicy(DefaultAuditPolicy):
    """Only retain allowlisted fields, even when the tool returns an error."""

    def capture_input(self, args: Any) -> dict[str, Any]:
        key = args.get("key") if isinstance(args, dict) else None
        if key is None:
            return {"mode": "directory"}
        if valid_preference_key(key):
            return {"mode": "key", "key": key}
        return {"mode": "invalid"}

    def capture_output(self, result: ToolResult) -> dict[str, Any]:
        try:
            payload = json.loads(result.content) if isinstance(result.content, str) else result.content
        except ValueError:
            return {"status": "invalid"}
        if not isinstance(payload, dict):
            return {"status": "invalid"}
        status = payload.get("status")
        if status not in ("directory", "read", "already_loaded", "unknown", "unavailable"):
            if payload.get("effective") == "next_turn":
                return {"status": "deleted" if payload.get("deleted") is True else "saved"}
            return {"status": "invalid"}
        entries = payload.get("keys" if status == "directory" else "entries")
        return {
            "status": status, "entry_count": len(entries) if isinstance(entries, list) else 0,
            "cached": status in ("read", "already_loaded", "directory"),
        }

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        return output

    def classify(self, output: Any, metadata: dict[str, Any]) -> str:
        return "rejected" if metadata["status"] in ("unknown", "unavailable", "invalid", "already_loaded") else "success"


class TaskAuditPolicy(DefaultAuditPolicy):
    keep_full = True
    input_keys = ("subagent_type", "description")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        return _preview(output)


class WorkTaskAuditPolicy(DefaultAuditPolicy):
    keep_full = True
    input_keys = ("target", "task_id", "plan_id", "review_id", "pr_number", "session_repo_id", "reason", "status")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        try:
            payload = json.loads(output) if isinstance(output, str) else output
        except ValueError:
            return _preview(output)
        return _fields(payload, "ok", "code", "reason", "target", "task_id", "session_repo_id", "plan_id", "repository", "task_root", "worktree", "status", "actor_user_id", "credentials_cleanup_requested")

    def classify(self, output: Any, metadata: dict[str, Any]) -> str:
        if metadata.get("ok") is False:
            return "rejected"
        return "success" if metadata.get("task_id") or metadata.get("worktree") else "rejected"


class ReviewLookupAuditPolicy(DefaultAuditPolicy):
    input_keys = ("review_id", "session_repo_id")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        try:
            payload = json.loads(output) if isinstance(output, str) else output
        except ValueError:
            return {}
        return _fields(payload, "ok", "code", "review_id", "repository_id", "session_repo_id",
                       "pr_number", "pull_request_id", "task_id", "head_sha", "status")

    def classify(self, output: Any, metadata: dict[str, Any]) -> str:
        return "success" if metadata.get("review_id") else "rejected"


class PlanStepAuditPolicy(DefaultAuditPolicy):
    keep_full = True
    input_keys = ("plan_id", "step_id")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        return {**_read_metadata(output), **_plan_step(output)}

    def classify(self, output: Any, metadata: dict[str, Any]) -> str:
        if isinstance(output, str) and output.startswith("前置步骤尚未验收"):
            return "blocked"
        if isinstance(output, str) and output.startswith("未找到"):
            return "rejected"
        return "success"


class TodoAuditPolicy(DefaultAuditPolicy):
    keep_full = True

    def capture_output(self, result: ToolResult) -> Any:
        return result.update.get("todos", result.content)

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        return _read_metadata(output)


class FileReadAuditPolicy(DefaultAuditPolicy):
    input_keys = ("file_path", "path", "offset", "limit")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        text = _text(output)
        return {
            **_read_metadata(text),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }


class SearchAuditPolicy(FileReadAuditPolicy):
    input_keys = ("path", "pattern", "glob", "query", "output_mode")


class ExecuteAuditPolicy(DefaultAuditPolicy):
    input_keys = ("command", "cwd", "timeout")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        metadata = _read_metadata(output)
        code = artifact.get("exit_code") if isinstance(artifact, dict) else None
        if type(code) is int:
            metadata["exit_code"] = code
            if code:
                metadata["error"] = _text(output)[:_PREVIEW_CHARS]
        return metadata

    def classify(self, output: Any, metadata: dict[str, Any]) -> str:
        if "exit_code" not in metadata:
            return "unavailable"
        return "error" if metadata["exit_code"] else "success"


class FileWriteAuditPolicy(DefaultAuditPolicy):
    input_keys = ("file_path", "replace_all")

    def capture_metadata(self, output: Any, *, artifact: Any = None) -> dict[str, Any]:
        return _read_metadata(output)


_DEFAULT = DefaultAuditPolicy()
_READ = FileReadAuditPolicy()
_SEARCH = SearchAuditPolicy()
_WRITE = FileWriteAuditPolicy()
_WORK_TASK = WorkTaskAuditPolicy()
PREFERENCE_TOOLS = frozenset({"get_user_preferences", "save_user_preference", "delete_user_preference"})
_PREFERENCE = PreferenceAuditPolicy()
_POLICIES: dict[str, ToolAuditPolicy] = {
    **dict.fromkeys(PREFERENCE_TOOLS, _PREFERENCE),
    "task": TaskAuditPolicy(),
    "get_plan": PlanStepAuditPolicy(),
    "readPlanStep": PlanStepAuditPolicy(),  # Historical tool receipts.
    "write_todos": TodoAuditPolicy(),
    "read_file": _READ,
    "ls": _READ,
    "grep": _SEARCH,
    "glob": _SEARCH,
    "execute": ExecuteAuditPolicy(),
    "write_file": _WRITE,
    "edit_file": _WRITE,
    "getReview": ReviewLookupAuditPolicy(),
    "openWorkTask": _WORK_TASK,
    "closeWorkTask": _WORK_TASK,
    "recoverTaskBranch": _WORK_TASK,
    "updateWorkTask": _WORK_TASK,
}


def policy_for_tool(name: str) -> ToolAuditPolicy:
    return _POLICIES.get(name, _DEFAULT)


def tool_failure_evidence(
    name: str, args: Any, terms: tuple[str, ...]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    policy = policy_for_tool(name)
    safe = sanitize(args, terms)
    return {"input": policy.capture_input(safe)}, {"input": safe} if policy.keep_full else None


def tool_evidence(
    name: str,
    args: Any,
    result: ToolMessage | Command[Any],
    terms: tuple[str, ...],
    *,
    call_id: str | None,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    policy = policy_for_tool(name)
    message = result if isinstance(result, ToolMessage) else None
    update = (
        result.update if isinstance(result, Command) and isinstance(result.update, dict) else {}
    )
    if message is None:
        message = next(
            (
                item
                for item in update.get("messages", ())
                if isinstance(item, ToolMessage) and item.tool_call_id == call_id
            ),
            None,
        )
    output = sanitize(
        policy.capture_output(
            ToolResult(
                content=message.content if message is not None else None,
                update=update,
            )
        ),
        terms,
    )
    metadata = policy.capture_metadata(output, artifact=message.artifact if message is not None else None)
    safe_args = sanitize(args, terms)
    detail = {"input": policy.capture_input(safe_args), "output": metadata}
    status = policy.classify(output, metadata)
    if message is not None and message.status == "error":
        status = "error"
    if status != "success":
        detail["evidence"] = _preview(output)
    full = {"input": safe_args, "output": output} if policy.keep_full else None
    return status, detail, full
