"""日志管道落盘检查：格式串、主角字段、文件路由一起验（走真实 ``setup_logging``）。

单元层面的事在 ``test_run_logging.py``；这里管的是「配好之后落盘长什么样」——
谁进了 agent.log、谁进了 api.log、``%(agent)s`` 有没有渲染出来。

日志目录必须重定向到 tmp_path：``logs/`` 是运行中的后端在写的滚动文件，
测试进程插进去写会把两边都搞乱。
"""

from __future__ import annotations

import logging
import logging.handlers
import pathlib
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt import ToolRuntime

from ai_coding_harness.agent.middleware.logging import LoggingMiddleware, brief
from ai_coding_harness.config import Settings
from ai_coding_harness.observability.logging import setup_logging

# 远超默认的 log_tool_arg_max(2000)，用来验截断真的按配置走
_HUGE = "x" * 3000


@pytest.fixture
def logs(tmp_path: pathlib.Path) -> Iterator[pathlib.Path]:
    """配好日志后把根 logger 复原，免得污染同一次 pytest 会话里的其他测试。"""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        setup_logging(Settings(log_dir=str(tmp_path)))
        yield tmp_path
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)


async def _run_one(logs: pathlib.Path) -> list[str]:
    """Exercise the middleware and read the real agent.log sink."""
    main = LoggingMiddleware(agent="main", arg_limit=2000, result_limit=300)
    planner = LoggingMiddleware(agent="planner", arg_limit=2000, result_limit=300)

    async def tool_call(middleware, name, args, content):
        request = ToolCallRequest(
            tool_call={"name": name, "args": args, "id": name},
            tool=None,
            state={},
            runtime=ToolRuntime(
                state={},
                context=None,
                config={},
                stream_writer=lambda _: None,
                tool_call_id=name,
                store=None,
            ),
        )

        async def handler(_request):
            return ToolMessage(content=content, tool_call_id=name)

        await middleware.awrap_tool_call(request, handler)

    async def model_handler(_request):
        return ModelResponse(result=[AIMessage(content="ok")])

    await tool_call(main, "read_file", {"file_path": "/p/a.py"}, "read")
    await planner.awrap_model_call(
        ModelRequest(model=SimpleNamespace(model_name="local-test"), messages=[]),
        model_handler,
    )
    await tool_call(planner, "write_file", {"content": _HUGE}, "ok")
    await tool_call(main, "task", {"subagent_type": "planner"}, "方案已定")

    logging.getLogger("ai_coding_harness.server.service").info("普通运行日志")
    logging.getLogger("ai_coding_harness.api.routes").info("接口日志")
    return (logs / "agent.log").read_text(encoding="utf-8").splitlines()


class TestAgentLog:
    async def test_actor_tags_in_order(self, logs):
        lines = await _run_one(logs)
        assert len(lines) == 5, lines
        assert [line.split("] [")[3].split("]", 1)[0] for line in lines] == [
            "main",
            "planner",
            "planner",
            "main",
            "-",
        ]

    async def test_model_and_tool_are_written_to_agent_log(self, logs):
        lines = await _run_one(logs)
        assert "调用模型 local-test" in lines[1]
        assert "工具完成 ← write_file" in lines[2]
        assert "参数=" + brief({"content": _HUGE}, 2000) in lines[2]
        assert lines[2].endswith("返回=ok")
        assert "工具完成 ← task" in lines[3] and "planner" in lines[3]
        assert "server.service" in lines[4]


class TestApiLog:
    async def test_runtime_logs_stay_out(self, logs):
        await _run_one(logs)
        api_text = (logs / "api.log").read_text(encoding="utf-8")
        assert "接口日志" in api_text
        assert "planner" not in api_text and "read_file" not in api_text


class TestByPassStateLog:
    """Redis 旁路状态的告警必须**落盘**。

    回归：``ai_coding_harness.infra.redis_cache`` 曾经既不在 api 前缀、也不在 agent 前缀里，
    于是「Redis 上的运行缓冲不可用」那句只进控制台 —— 用户反复看到它，日志里却一个字
    都没有，无从判断是连不上还是运行期降级。
    """

    def test_redis_degradation_lands_in_agent_log(self, logs):
        logging.getLogger("ai_coding_harness.infra.redis_cache").warning(
            "Redis 上的 运行缓冲 不可用，本进程后续退回进程内实现"
        )
        text = (logs / "agent.log").read_text(encoding="utf-8")
        assert "运行缓冲" in text, "旁路状态的降级告警要能在日志里查到"

    def test_redis_logs_stay_out_of_api_log(self, logs):
        logging.getLogger("ai_coding_harness.infra.redis_cache").warning("Redis 不可用")
        assert "Redis 不可用" not in (logs / "api.log").read_text(encoding="utf-8")


def test_a_locked_api_log_falls_back_to_a_process_specific_file(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_handler = logging.handlers.RotatingFileHandler
    fallback_lines: list[str] = []

    class HandlesFallback(real_handler):
        def __init__(self, filename, *args, **kwargs):
            path = pathlib.Path(filename)
            fallback_lines.append(str(path))
            if path.name == "api.log":
                raise PermissionError(13, "locked", str(path))
            super().__init__(filename, *args, **kwargs)

    monkeypatch.setattr(logging.handlers, "RotatingFileHandler", HandlesFallback)
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        path = setup_logging(Settings(_env_file=None, log_dir=str(tmp_path)))
        logging.getLogger("ai_coding_harness.api.routes").info("fallback works")
        for handler in list(root.handlers):
            handler.flush()
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)

    assert path.name == f"api.{__import__('os').getpid()}.log"
    assert "fallback works" in path.read_text(encoding="utf-8")
