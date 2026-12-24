"""Find verified completed plan steps at complete tool-batch boundaries."""

from __future__ import annotations

import json

from langchain_core.messages import AIMessage, ToolMessage


def completed_step_boundaries(messages: list) -> list[int]:
    """A requested transition or an error response is never a completed step."""
    boundaries = []
    calls, results, completed = {}, set(), False
    for index, message in enumerate(messages):
        if isinstance(message, AIMessage):
            calls = {call["id"]: call for call in message.tool_calls}
            results, completed = set(), False
            continue
        if not isinstance(message, ToolMessage):
            calls, results, completed = {}, set(), False
            continue
        call = calls.get(message.tool_call_id)
        if call is None:
            continue
        results.add(message.tool_call_id)
        if call["name"] == "recordPlanStep" and message.status != "error":
            try:
                result = json.loads(message.text)
            except (ValueError, TypeError):
                result = None
            args = call["args"]
            if (
                isinstance(result, dict) and not result.get("error")
                and result.get("status") == args.get("status") == "done"
                and isinstance(result.get("plan_id"), int) and result["plan_id"] > 0
                and result["plan_id"] == args.get("plan_id")
                and isinstance(result.get("step_id"), str) and result["step_id"]
                and result["step_id"] == args.get("step_id")
                and isinstance(result.get("plan_status"), str) and result["plan_status"]
            ):
                completed = True
        if completed and results == calls.keys():
            boundaries.append(index + 1)
    return boundaries
