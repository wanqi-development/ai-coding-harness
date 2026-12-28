"""Model-facing failures contain facts, never a suggested tool call or raw arguments."""

import json

from pydantic import ValidationError


def tool_error(code: str, message: str, **details: object) -> str:
    result = {"ok": False, "code": code, "message": message}
    if details:
        result["details"] = details
    return json.dumps(result, ensure_ascii=False)


def invalid_arguments(exc: ValidationError) -> str:
    # Extra keys, custom messages and validator contexts may include user input.
    errors = [
        {"field": list(item["loc"]) if item["type"] != "extra_forbidden" else [],
         "type": item["type"]}
        for item in exc.errors(include_input=False, include_context=False, include_url=False)[:8]
    ]
    return tool_error("INVALID_ARGUMENTS", "工具参数不符合约束。", errors=errors)


def is_tool_error(content: object) -> bool:
    if not isinstance(content, str) or not content.startswith("{"):
        return False
    try:
        value = json.loads(content)
    except ValueError:
        return False
    return value.get("ok") is False and "code" in value and "message" in value


class BindingError(ValueError):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code, self.details = code, details
