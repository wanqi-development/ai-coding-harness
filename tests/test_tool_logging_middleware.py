from __future__ import annotations

import logging
from asyncio import CancelledError
from types import SimpleNamespace

import pytest
from langchain.agents.middleware import ModelRequest, ToolCallRequest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware import logging as middleware_logging
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.logging import LoggingMiddleware
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.safety.redact import REDACTED

_LOGGER = "ai_coding_harness.agent.middleware.logging"


def _request(*, name="execute", args=None):
    runtime = SimpleNamespace(
        tool_call_id="call-1",
        config={"run_id": "parent-1"},
        execution_info=SimpleNamespace(task_id="task-1"),
    )
    return ToolCallRequest(
        tool_call={
            "name": name,
            "args": args if args is not None else {"command": "pwd"},
            "id": "call-1",
        },
        tool=None,
        state={},
        runtime=runtime,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_user_preferences", "save_user_preference", "delete_user_preference"])
async def test_preference_body_is_private_even_on_exception(caplog, name):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    middleware = LoggingMiddleware(agent="main", arg_limit=200, result_limit=200)
    request = _request(name=name, args={"key": "git.branch", "content": "private-input"})

    async def handler(request):
        return ToolMessage(content="private-result", tool_call_id="call-1", name=name)

    async def fail(request):
        raise ValueError("private-failure")

    assert (await middleware.awrap_tool_call(request, handler)).content == "private-result"
    failure = await middleware.awrap_tool_call(request, fail)
    assert failure.status == "error" and "private-failure" not in failure.text
    assert name in caplog.text and "private-" not in caplog.text


@pytest.mark.asyncio
async def test_tool_is_logged_once_with_input_output_and_duration(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    middleware = LoggingMiddleware(agent="coder", arg_limit=200, result_limit=200)
    result = ToolMessage(content="done", tool_call_id="call-1", name="execute")

    async def handler(request):
        return result

    returned = await middleware.awrap_tool_call(_request(), handler)

    records = [record for record in caplog.records if record.name == _LOGGER]
    assert returned is result
    assert len(records) == 1
    assert records[0].agent == "coder"
    assert "工具完成 ← execute" in records[0].getMessage()
    assert "status=success" in records[0].getMessage()
    assert "call_id=call-1" in records[0].getMessage()
    assert "parent=parent-1" in records[0].getMessage()
    assert "pwd" in records[0].getMessage() and "done" in records[0].getMessage()


@pytest.mark.asyncio
async def test_error_tool_message_is_logged_as_error(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    middleware = LoggingMiddleware(agent="main", arg_limit=200, result_limit=200)

    async def handler(request):
        return ToolMessage(
            content="permission denied",
            tool_call_id="call-1",
            name="execute",
            status="error",
        )

    await middleware.awrap_tool_call(_request(), handler)

    records = [record for record in caplog.records if record.name == _LOGGER]
    assert len(records) == 1
    assert "status=error" in records[0].getMessage()
    assert "permission denied" in records[0].getMessage()


async def test_guard_rejection_does_not_enter_execution_logging(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    guard = BoundaryMiddleware(policy_for("planner"))
    middleware = LoggingMiddleware(agent="planner", arg_limit=200, result_limit=200)

    async def execute(_request):
        pytest.fail("a rejected write must never execute")

    async def logged(request):
        return await middleware.awrap_tool_call(request, execute)

    result = await guard.awrap_tool_call(
        _request(name="write_file", args={"file_path": "/ai_coding/project/a.py"}),
        logged,
    )
    assert result.status == "error"
    assert not [record for record in caplog.records if record.name == _LOGGER]


async def test_command_logs_only_the_paired_tool_reply_and_masks_before_truncation(
    caplog, monkeypatch
):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    secret = "private-test-credential"
    monkeypatch.setattr(middleware_logging, "get_redact_terms", lambda: (secret,))
    middleware = LoggingMiddleware(
        agent="main",
        arg_limit=200,
        result_limit=8,
        delegation_result_limit=40,
    )
    result = Command(
        update={
            "messages": [
                ToolMessage(
                    content=f"public reply {secret}", tool_call_id="call-1", status="error"
                ),
                HumanMessage(content="unrelated state"),
            ],
            "other_state": "not for logging",
        }
    )

    async def handler(_request):
        return result

    returned = await middleware.awrap_tool_call(
        _request(name="task", args={"key": secret}), handler
    )
    assert returned is result
    (record,) = [record for record in caplog.records if record.name == _LOGGER]
    text = record.getMessage()
    assert "status=error" in text and "返回=public reply " in text
    assert text.count(REDACTED) == 2
    assert secret[:8] not in text and "unrelated state" not in text and "other_state" not in text


async def test_model_failure_logs_redacted_stack_and_propagates_original_error(caplog, monkeypatch):
    secret = "private-model-credential"
    monkeypatch.setattr(middleware_logging, "get_redact_terms", lambda: (secret,))
    middleware = LoggingMiddleware(agent="main", arg_limit=200, result_limit=200)
    exc = RuntimeError(secret)

    async def handler(_request):
        raise exc

    request = ModelRequest(model=SimpleNamespace(model_name="main-model"), messages=[])
    with pytest.raises(RuntimeError) as caught:
        await middleware.awrap_model_call(request, handler)
    assert caught.value is exc
    (record,) = [record for record in caplog.records if record.name == _LOGGER]
    text = record.getMessage()
    assert record.levelno == logging.ERROR
    assert "调用模型 main-model" in text and "路由=主模型, 状态=失败" in text
    assert "traceback=Traceback" in text and "in handler" in text
    assert secret not in text and "\n" not in text


@pytest.mark.asyncio
async def test_exception_logs_one_redacted_chained_traceback_and_returns_error(caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    middleware = LoggingMiddleware(agent="planner", arg_limit=200, result_limit=200)

    secret = "private-test-credential"
    monkeypatch.setattr(middleware_logging, "get_redact_terms", lambda: (secret,))

    async def handler(request):
        try:
            raise RuntimeError(secret)
        except RuntimeError as exc:
            raise ValueError("tool failed") from exc

    result = await middleware.awrap_tool_call(_request(args={"command": secret}), handler)

    records = [record for record in caplog.records if record.name == _LOGGER]
    assert len(records) == 1
    record = records[0]
    message = record.getMessage()
    assert record.levelno == logging.ERROR
    assert result.status == "error" and result.tool_call_id == "call-1"
    assert "status=error" in message
    assert "ValueError: tool failed" in message
    assert "traceback=Traceback (most recent call last)" in message
    assert "in handler" in message and "RuntimeError:" in message
    assert secret not in message and "\n" not in message


@pytest.mark.parametrize("exc", [GraphBubbleUp(), TurnStop("stop"), CancelledError()])
async def test_control_flow_propagates_without_an_error_log(exc, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    middleware = LoggingMiddleware(agent="main", arg_limit=200, result_limit=200)

    async def handler(request):
        raise exc

    with pytest.raises(type(exc)) as caught:
        await middleware.awrap_tool_call(_request(), handler)
    assert caught.value is exc
    assert not caplog.records
