"""兜底：切模型的行为 + 留痕 + 装配位置。

留痕的目标是「事后能查出一轮到底跑在哪家模型上」—— 上游 ``ModelFallbackMiddleware``
兜底成功时一声不响，这条痕是它唯一的记录点，所以断言要钉到**字段**（角色、两个模型名、
异常类型/状态码），而不只是「有日志」。

脱敏那条红线也钉在这里：异常摘要只取类型与状态码，**不取原文** —— 供应商的报错体可能
把 api key 原样回显。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import openai
import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse, ModelRetryMiddleware
from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp

from ai_coding_harness.agent import graph as graph_module
from ai_coding_harness.agent import model_adapters
from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.llm import build_fallback, build_model
from ai_coding_harness.agent.middleware import (
    FALLBACK_LOG_TAG,
    FallbackMiddleware,
    HistoryRepairMiddleware,
    ReasoningHistoryMiddleware,
    StreamUsageMiddleware,
)
from ai_coding_harness.agent.middleware import fallback as fallback_module
from ai_coding_harness.agent.middleware.execution_audit import ExecutionModelAuditMiddleware
from ai_coding_harness.agent.middleware.fallback import (
    CIRCUIT_LOG_TAG,
    ModelRouter,
    _circuit_key,
    _error_summary,
    reset_circuits,
)
from ai_coding_harness.agent.middleware.logging import LoggingMiddleware
from ai_coding_harness.agent.middleware.todo_binding import TodoBindingMiddleware
from ai_coding_harness.agent.model_errors import is_retryable_model_error
from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.config import ModelConfig, Settings
from ai_coding_harness.infra.circuit import MemoryCircuitStore
from ai_coding_harness.observability.logging import MAIN_AGENT
from tests.agent_middleware import graph_middleware

# 只构建图 / 只建客户端对象，都不发请求：假 key + 不可达的 base_url
_UNREACHABLE = "http://127.0.0.1:1/v1"


def _model(name: str) -> BaseChatModel:
    return init_chat_model(
        model=name,
        model_provider="openai",
        api_key="dummy",
        base_url=_UNREACHABLE,
    )


def _rate_limited(message: str) -> Exception:
    """真 SDK 的异常形状（带 ``status_code``、原文里常夹带密钥）。"""
    return openai.RateLimitError(
        message,
        response=httpx.Response(
            429, request=httpx.Request("POST", f"{_UNREACHABLE}/chat/completions")
        ),
        body=None,
    )


def _request(primary: BaseChatModel) -> ModelRequest:
    return ModelRequest(model=primary, messages=[])


def _logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if FALLBACK_LOG_TAG in r.getMessage()]


def _ok(text: str) -> ModelResponse:
    return ModelResponse(result=[AIMessage(content=text)])


# -- 中间件行为 --------------------------------------------------------------


def _retry() -> ModelRetryMiddleware:
    return ModelRetryMiddleware(
        max_retries=3, retry_on=is_retryable_model_error, on_failure="error", initial_delay=0,
    )


async def test_direct_calls_share_chat_circuit_but_pin_only_the_current_operation(caplog):
    primary, fallback = _model("primary"), _model("backup")
    now = 0
    store = MemoryCircuitStore(lambda: now)
    options = {
        "role": "qa", "fallback": fallback, "user_id": 17, "circuit": store,
        "circuit_threshold": 2, "circuit_cooldown": 60,
    }
    chat = FallbackMiddleware(agent=MAIN_AGENT, **options)

    def router():
        return ModelRouter(agent="memory", sticky=True, **options)

    async def handler(request):
        if request.model is primary:
            raise ConnectionError
        return _ok("backup")

    assert (await chat.awrap_model_call(_request(primary), handler)).result
    failure = _rate_limited("private material")
    failure.body = {"message": "private material"}
    invoke = AsyncMock(side_effect=[failure, "primary"])
    backup = AsyncMock(return_value="backup")
    current = router()
    assert await current.invoke(primary, invoke, backup) == "backup"
    assert "private material" not in caplog.text
    # The chat failure and memory failure together open the circuit for both clients.
    chat_handler = AsyncMock(return_value=_ok("backup"))
    await chat.awrap_model_call(_request(primary), chat_handler)
    assert chat_handler.await_count == 1 and chat_handler.await_args.args[0].model is fallback
    other = router()
    assert await other.invoke(primary, invoke, backup) == "backup"
    now += 61
    assert await other.invoke(primary, invoke, backup) == "backup"
    assert await current.invoke(primary, invoke, backup) == "backup"
    assert invoke.await_count == 1
    assert await router().invoke(primary, invoke, backup) == "primary"
    assert invoke.await_count == 2 and backup.await_count == 4


class TestFallbackMiddleware:
    async def test_middleware_retries_native_timeouts_before_switching_and_counts_one_failure(
        self, monkeypatch,
    ):
        attempts: list[tuple[str, float]] = []

        async def provider(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            attempts.append((host, request.extensions["timeout"]["read"]))
            if host == "primary.test" or len(attempts) == 5:
                raise httpx.ReadTimeout("simulated request timeout", request=request)
            chunk = {
                "id": "test-chunk", "object": "chat.completion.chunk", "created": 0,
                "model": "fallback", "choices": [{
                    "index": 0, "delta": {"role": "assistant", "content": "备用回答"},
                    "finish_reason": "stop",
                }],
            }
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )

        settings = Settings(
            _env_file=None, model_primary_timeout_seconds=0.5, model_fallback_timeout_seconds=1.5,
            agent_models={
                "qa": ModelConfig(
                    model="primary", api_key="dummy", base_url="https://primary.test/v1",
                    max_retries=1,
                ),
                "fallback": ModelConfig(
                    model="fallback", api_key="dummy", base_url="https://fallback.test/v1",
                    max_retries=1,
                ),
            },
        )
        model_class = model_adapters.ReasoningContentChatOpenAI
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            monkeypatch.setattr(
                model_adapters, "ReasoningContentChatOpenAI",
                lambda **kwargs: model_class(http_async_client=client, **kwargs),
            )
            primary = build_model(settings, role="qa")
            fallback = build_fallback(settings, role="qa")
            assert fallback is not None
            store = MemoryCircuitStore()
            routing = FallbackMiddleware(
                role="qa", agent=MAIN_AGENT, fallback=fallback, circuit=store, circuit_threshold=2,
            )
            retry = _retry()

            async def handler(request: ModelRequest) -> ModelResponse:
                return ModelResponse(result=[await request.model.ainvoke("继续")])

            async def with_retry(request: ModelRequest) -> ModelResponse:
                return await retry.awrap_model_call(request, handler)

            result = await routing.awrap_model_call(_request(primary), with_retry)
            state = await store.acquire(_circuit_key(primary, None), cooldown=60, lease_seconds=60)
            assert state.ticket is not None and not state.ticket.probe_token
            opened = await store.complete(state.ticket, "failure", threshold=2)
            assert opened and (opened.state, opened.failures) == ("open", 2)

        assert result.result[0].content == "备用回答"
        assert attempts == [("primary.test", 0.5)] * 4 + [("fallback.test", 1.5)] * 2

    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    async def test_nonretryable_provider_status_can_fall_back_without_opening_circuit(self, status):
        primary, fallback = _model("primary"), _model("fallback")
        routing = FallbackMiddleware(
            role="qa", agent=MAIN_AGENT, fallback=fallback, circuit=MemoryCircuitStore(),
            circuit_threshold=1,
        )
        retry = _retry()
        tried: list[BaseChatModel] = []

        async def handler(request: ModelRequest) -> ModelResponse:
            tried.append(request.model)
            if request.model is primary:
                raise openai.APIStatusError(
                    "permanent error",
                    response=httpx.Response(status, request=httpx.Request("POST", _UNREACHABLE)),
                    body=None,
                )
            return _ok("备用回答")

        async def with_retry(request: ModelRequest) -> ModelResponse:
            return await retry.awrap_model_call(request, handler)

        for _ in range(2):
            assert (await routing.awrap_model_call(_request(primary), with_retry)).result
        assert tried == [primary, fallback] * 2

    async def test_primary_failure_switches_to_the_fallback_and_logs(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
    ):

        from tests.turn_context import turn_context

        turn = turn_context()
        monkeypatch.setattr(
            "ai_coding_harness.agent.middleware.logging.current_turn", lambda: turn,
        )
        primary, fallback = _model("glm-5.3-flash"), _model("deepseek-v4-pro")
        middleware = FallbackMiddleware(
            role="plan", agent=MAIN_AGENT, fallback=fallback
        )
        tried: list[str] = []

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            tried.append(name)
            if name == "glm-5.3-flash":
                raise _rate_limited("主导挂了")
            return _ok("兜底答的")

        log = LoggingMiddleware(agent=MAIN_AGENT, arg_limit=200, result_limit=200)

        async def logged(request: ModelRequest) -> ModelResponse:
            return await log.awrap_model_call(request, handler)

        with caplog.at_level(logging.INFO):
            out = await middleware.awrap_model_call(_request(primary), logged)

        assert [m.content for m in out.result] == ["兜底答的"]
        assert tried == ["glm-5.3-flash", "deepseek-v4-pro"], "先主导、后兜底"
        assert turn.accounting.calls_by_role == {MAIN_AGENT: (1, 0)}
        failed, succeeded = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("调用模型 ")
        ]
        assert "glm-5.3-flash" in failed and "路由=主模型, 状态=失败" in failed
        assert "输入 未返回, 输出 未返回" in failed and "traceback=Traceback" in failed
        assert "deepseek-v4-pro" in succeeded and "路由=备用模型, 状态=成功" in succeeded

        (record,) = _logs(caplog)
        assert record.levelname == "WARNING"
        assert "role=plan" in record.getMessage()
        assert "primary=glm-5.3-flash" in record.getMessage()
        assert "fallback=deepseek-v4-pro" in record.getMessage()
        assert "error=RateLimitError/429" in record.getMessage()
        # 主控那一行要落进 %(agent)s 列（与其它运行日志同口径），不是「-」
        assert record.agent == MAIN_AGENT

    async def test_fallback_audits_failure_and_usage_on_separate_routes(self, monkeypatch):
        recorder = Mock(
            terms=(), start_record=AsyncMock(side_effect=[11, 12]), finish_record=AsyncMock(),
        )
        monkeypatch.setattr(
            "ai_coding_harness.agent.middleware.execution_audit.current_recorder", lambda: recorder,
        )
        primary, fallback = _model("primary"), _model("fallback")
        routing = FallbackMiddleware(role="plan", agent=MAIN_AGENT, fallback=fallback)
        audit = ExecutionModelAuditMiddleware(MAIN_AGENT)

        async def provider(request: ModelRequest) -> ModelResponse:
            if request.model is primary:
                raise _rate_limited("rate limited")
            return ModelResponse(result=[AIMessage(
                content="ok",
                usage_metadata={"input_tokens": 120, "output_tokens": 8, "total_tokens": 128},
            )])

        async def audited(request: ModelRequest) -> ModelResponse:
            return await audit.awrap_model_call(request, provider)

        await routing.awrap_model_call(_request(primary), audited)
        first, second = recorder.start_record.await_args_list
        assert [first.kwargs["name"], second.kwargs["name"]] == ["primary", "fallback"]
        assert first.kwargs["call_id"] != second.kwargs["call_id"]
        failed, succeeded = recorder.finish_record.await_args_list
        assert (failed.args[0], failed.kwargs["status"]) == (11, "error")
        assert (succeeded.args[0], succeeded.kwargs["status"]) == (12, "success")
        failure = failed.kwargs["detail"]
        assert failure["route"] == "主模型"
        assert failure["status_code"] == 429
        assert "input_tokens" not in failure and "output_tokens" not in failure
        usage = succeeded.kwargs["detail"]
        assert usage["route"] == "备用模型"
        assert (usage["input_tokens"], usage["output_tokens"]) == (120, 8)

    async def test_without_fallback_logs_returned_usage(self, caplog):
        middleware = LoggingMiddleware(agent="planner", arg_limit=200, result_limit=200)

        async def handler(request):
            return ModelResponse(result=[AIMessage(
                content="not for the log",
                usage_metadata={"input_tokens": 120, "output_tokens": 8, "total_tokens": 128},
            )])

        with caplog.at_level(logging.INFO):
            await middleware.awrap_model_call(_request(_model("primary")), handler)
        (record,) = [r for r in caplog.records if r.getMessage().startswith("调用模型 ")]
        assert record.agent == "planner"
        assert "调用模型 primary, 耗时 " in record.getMessage()
        assert "输入 120 token, 输出 8 token, 路由=主模型, 状态=成功" in record.getMessage()
        assert "not for the log" not in record.getMessage()

    async def test_success_writes_nothing_and_never_touches_the_fallback(
        self, caplog: pytest.LogCaptureFixture
    ):
        primary, fallback = _model("glm-5.3-flash"), _model("deepseek-v4-pro")
        middleware = FallbackMiddleware(
            role="plan", agent=MAIN_AGENT, fallback=fallback
        )
        tried: list[str] = []

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            tried.append(name)
            if name != "glm-5.3-flash":
                raise AssertionError("主导成功时不该动兜底")
            return _ok("正常答的")

        with caplog.at_level(logging.WARNING):
            out = await middleware.awrap_model_call(_request(primary), handler)

        assert [m.content for m in out.result] == ["正常答的"]
        assert tried == ["glm-5.3-flash"]
        assert _logs(caplog) == []

    async def test_all_failed_raises_the_fallback_error_then_logs_once(
        self, caplog: pytest.LogCaptureFixture
    ):
        """上游抛的是**兜底那次**的异常（``raise last_exception``）—— 容易误读成主导的。"""
        primary, fallback = _model("glm-5.3-flash"), _model("deepseek-v4-pro")
        middleware = FallbackMiddleware(
            role="coder", agent="coder", fallback=fallback
        )

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            raise _rate_limited("主导挂了" if name == "glm-5.3-flash" else "兜底也挂了")

        with caplog.at_level(logging.WARNING), pytest.raises(openai.RateLimitError) as excinfo:
            await middleware.awrap_model_call(_request(primary), handler)

        assert "兜底也挂了" in str(excinfo.value)

        records = _logs(caplog)
        assert len(records) == 1, "只有一次兜底尝试，只该留一条痕"
        assert "role=coder" in records[0].getMessage()
        assert records[0].agent == "coder"

    def test_error_summary_never_carries_the_raw_text(self):
        """红线：报错原文可能带密钥，摘要只留类型与状态码。"""
        exc = _rate_limited("invalid api key: sk-should-not-be-logged")

        assert _error_summary(exc) == "RateLimitError/429"
        assert "sk-should-not-be-logged" not in _error_summary(exc)

    def test_error_summary_keeps_a_sanitized_supplier_message(self):
        exc = openai.RateLimitError(
            "quota exceeded near sk-should-not-be-logged",
            response=httpx.Response(
                429,
                request=httpx.Request("POST", f"{_UNREACHABLE}/chat/completions"),
            ),
            body={"error": {"message": "quota exceeded near sk-should-not-be-logged"}},
        )

        summary = _error_summary(exc)

        assert "detail=quota exceeded" in summary
        assert "sk-should-not-be-logged" not in summary

    def test_error_summary_reads_a_flattened_supplier_error(self):
        exc = openai.BadRequestError(
            "unsupported parameter",
            response=httpx.Response(
                400,
                request=httpx.Request("POST", f"{_UNREACHABLE}/responses"),
            ),
            body={
                "message": "Unsupported parameter: 'temperature' is not supported",
                "type": "invalid_request_error",
                "param": "temperature",
                "code": None,
            },
        )

        summary = _error_summary(exc)

        assert "detail=Unsupported parameter: 'temperature'" in summary
        assert "param=temperature" in summary

    def test_error_summary_falls_back_to_the_response_body(self):
        response = httpx.Response(
            400,
            request=httpx.Request("POST", f"{_UNREACHABLE}/responses"),
            json={"detail": "bad input"},
            headers={"x-request-id": "req-123"},
        )
        exc = openai.BadRequestError("bad request", response=response, body=None)

        summary = _error_summary(exc)

        assert "detail=bad input" in summary
        assert "request_id=req-123" in summary

    def test_error_summary_without_a_status_code(self):
        assert _error_summary(ValueError("boom")) == "ValueError"
        assert _error_summary(None) == "-"


# -- 熔断（自己写的状态机）---------------------------------------------------


class _Clock:
    """可控时钟：验「冷却到点放探针」不用真等 60 秒。"""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _circuit_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if CIRCUIT_LOG_TAG in r.getMessage()]


class TestCircuitBreaker:
    """主导连续失败到阈值就开闸；冷却期内不再撞它，冷却到点放一次探针。"""

    @pytest.fixture(autouse=True)
    def _isolated(self):
        """状态挂在模块级字典上，会跨用例串味。"""
        reset_circuits()
        yield
        reset_circuits()

    def _middleware(self, *, threshold: int, cooldown: float = 60.0) -> FallbackMiddleware:
        return FallbackMiddleware(
            role="plan",
            agent=MAIN_AGENT,
            fallback=_model("deepseek-v4-pro"),
            circuit_threshold=threshold,
            circuit_cooldown=cooldown,
        )

    def _handler(self, tried: list[str], *, primary_fails: list[bool]) -> Any:
        """``primary_fails`` 是长度 1 的可变开关：测试中途翻转它模拟「主导恢复」。"""

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            tried.append(name)
            if name == "glm-5.3-flash":
                if primary_fails[0]:
                    raise _rate_limited("主导挂了")
                return _ok("主导恢复了")
            return _ok("兜底答的")

        return handler

    async def test_opens_at_the_threshold_then_stops_touching_the_primary(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        clock = _Clock()
        monkeypatch.setattr(fallback_module, "_now", clock)
        middleware = self._middleware(threshold=2)
        tried: list[str] = []
        handler = self._handler(tried, primary_fails=[True])
        primary = _model("glm-5.3-flash")

        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                out = await middleware.awrap_model_call(_request(primary), handler)
            clock.advance(10)
            await middleware.awrap_model_call(_request(primary), handler)

        assert [m.content for m in out.result] == ["兜底答的"]
        assert tried == [
            # 前两轮各撞一次主导（第 2 次撞完到阈值，当轮就开闸）
            "glm-5.3-flash", "deepseek-v4-pro",
            "glm-5.3-flash", "deepseek-v4-pro",
            # 第 3、4 轮一下都没撞主导 —— 这就是熔断省掉的那段等待
            "deepseek-v4-pro",
            "deepseek-v4-pro",
        ]

        opened, skipped = _circuit_logs(caplog)[0], _circuit_logs(caplog)[-1]
        assert "primary=glm-5.3-flash" in opened.getMessage()
        assert "state=open" in opened.getMessage()
        assert "failures=2" in opened.getMessage()
        assert "cooldown=60s" in opened.getMessage()
        assert opened.agent == MAIN_AGENT
        assert "state=open" in skipped.getMessage()
        assert "age=10s" in skipped.getMessage(), "skip 那行要能看出开闸多久了"
        assert "fallback=deepseek-v4-pro" in skipped.getMessage()
        # 熔断期的轮次不再有 MODEL_FALLBACK 那行 —— 路由由上面这行交代
        assert len(_logs(caplog)) == 2

    async def test_a_success_clears_the_count(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        """计数是**连续**失败：中间成功一次就该归零，否则零散故障会攒出一场熔断。"""
        monkeypatch.setattr(fallback_module, "_now", _Clock())
        middleware = self._middleware(threshold=2)
        tried: list[str] = []
        fails = [True]
        handler = self._handler(tried, primary_fails=fails)
        primary = _model("glm-5.3-flash")

        with caplog.at_level(logging.WARNING):
            await middleware.awrap_model_call(_request(primary), handler)  # 失败 1
            fails[0] = False
            await middleware.awrap_model_call(_request(primary), handler)  # 成功 → 归零
            fails[0] = True
            await middleware.awrap_model_call(_request(primary), handler)  # 失败 1，不是 2

        assert tried.count("glm-5.3-flash") == 3, "三次都该撞主导"
        # 不归零的话第 3 次就到阈值了 —— 这条断言就是「计数是连续的」的判据
        assert _circuit_logs(caplog) == []

    async def test_threshold_zero_turns_it_off(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        monkeypatch.setattr(fallback_module, "_now", _Clock())
        middleware = self._middleware(threshold=0)
        tried: list[str] = []
        handler = self._handler(tried, primary_fails=[True])
        primary = _model("glm-5.3-flash")

        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                await middleware.awrap_model_call(_request(primary), handler)

        assert tried.count("glm-5.3-flash") == 5, "关掉熔断＝退回每轮都撞一遍"
        assert _circuit_logs(caplog) == []

    async def test_the_probe_closes_the_circuit_when_the_primary_is_back(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        clock = _Clock()
        monkeypatch.setattr(fallback_module, "_now", clock)
        middleware = self._middleware(threshold=1)
        tried: list[str] = []
        fails = [True]
        handler = self._handler(tried, primary_fails=fails)
        primary = _model("glm-5.3-flash")

        with caplog.at_level(logging.WARNING):
            await middleware.awrap_model_call(_request(primary), handler)  # 撞死 → 开闸
            await middleware.awrap_model_call(_request(primary), handler)  # 冷却中：直接兜底
            clock.advance(60)  # 到点
            fails[0] = False
            out = await middleware.awrap_model_call(_request(primary), handler)  # 探针

        assert [m.content for m in out.result] == ["主导恢复了"]
        assert tried == [
            "glm-5.3-flash", "deepseek-v4-pro",
            "deepseek-v4-pro",
            "glm-5.3-flash",
        ]
        assert "state=closed" in _circuit_logs(caplog)[-1].getMessage()

    async def test_the_probe_reopens_the_circuit_when_the_primary_is_still_down(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        clock = _Clock()
        monkeypatch.setattr(fallback_module, "_now", clock)
        middleware = self._middleware(threshold=1)
        tried: list[str] = []
        handler = self._handler(tried, primary_fails=[True])
        primary = _model("glm-5.3-flash")

        with caplog.at_level(logging.WARNING):
            await middleware.awrap_model_call(_request(primary), handler)
            await middleware.awrap_model_call(_request(primary), handler)
            clock.advance(60)
            await middleware.awrap_model_call(_request(primary), handler)  # 探针又撞死
            await middleware.awrap_model_call(_request(primary), handler)  # 重新开闸 → 直接兜底

        assert tried == [
            "glm-5.3-flash", "deepseek-v4-pro",
            "deepseek-v4-pro",
            "glm-5.3-flash", "deepseek-v4-pro",
            "deepseek-v4-pro",
        ]
        states = [
            "reopen" if "state=reopen" in r.getMessage() else "open"
            for r in _circuit_logs(caplog)
        ]
        assert states == ["open", "open", "reopen", "open"], "探针失败＝重新计时，不是加长"

    async def test_only_the_primary_is_counted_and_the_fallback_is_not(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        """兜底的失败记到主导账上的话，一家坏会连带把另一家的闸也拉下来。"""
        monkeypatch.setattr(fallback_module, "_now", _Clock())
        middleware = self._middleware(threshold=2)
        tried: list[str] = []
        primary = _model("glm-5.3-flash")
        fallback_fails = [True]

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            tried.append(name)
            if name == "glm-5.3-flash" or fallback_fails[0]:
                raise _rate_limited(f"{name} 挂了")
            return _ok("兜底答的")

        with caplog.at_level(logging.WARNING):
            with pytest.raises(openai.RateLimitError):  # 两家都挂了，这次整轮失败
                await middleware.awrap_model_call(_request(primary), handler)
            fallback_fails[0] = False
            await middleware.awrap_model_call(_request(primary), handler)  # 主导第 2 次失败
            await middleware.awrap_model_call(_request(primary), handler)  # 开闸 → 直接兜底

        # 若兜底那次也算数，第 2 轮就不会再撞主导（tried 里会少一个主导）
        assert tried == [
            "glm-5.3-flash", "deepseek-v4-pro",
            "glm-5.3-flash", "deepseek-v4-pro",
            "deepseek-v4-pro",
        ]
        opened = _circuit_logs(caplog)[0].getMessage()
        assert "failures=2" in opened, "两轮 = 主导两次失败，兜底那次不在账上"

    async def test_a_control_flow_exception_is_neither_counted_nor_sticky(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        """GraphBubbleUp 是暂停/恢复这类控制流，跟供应商健康无关：不计数、原样抛。"""
        clock = _Clock()
        monkeypatch.setattr(fallback_module, "_now", clock)
        middleware = self._middleware(threshold=1)
        tried: list[str] = []
        bubble = [True]
        primary = _model("glm-5.3-flash")

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            tried.append(name)
            if name == "glm-5.3-flash" and bubble[0]:
                raise GraphBubbleUp("控制流")
            return _ok("答了")

        with caplog.at_level(logging.WARNING), pytest.raises(GraphBubbleUp):
            await middleware.awrap_model_call(_request(primary), handler)

        bubble[0] = False
        with caplog.at_level(logging.WARNING):
            out = await middleware.awrap_model_call(_request(primary), handler)

        assert tried == ["glm-5.3-flash", "glm-5.3-flash"], "没被当成失败，主导照撞"
        assert [m.content for m in out.result] == ["答了"]
        assert _circuit_logs(caplog) == []

    async def test_the_probe_flag_is_released_when_the_probe_is_interrupted(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ):
        """探针撞上控制流异常时没有结论 —— 不放掉标志，这个熔断窗就再也不会被探。"""
        clock = _Clock()
        monkeypatch.setattr(fallback_module, "_now", clock)
        middleware = self._middleware(threshold=1)
        tried: list[str] = []
        mode = ["down"]
        primary = _model("glm-5.3-flash")

        async def handler(request: ModelRequest) -> ModelResponse:
            name = request.model.model_name  # type: ignore[union-attr]
            tried.append(name)
            if name != "glm-5.3-flash":
                return _ok("兜底答的")
            if mode[0] == "down":
                raise _rate_limited("主导挂了")
            if mode[0] == "bubble":
                raise GraphBubbleUp("控制流")
            return _ok("主导恢复了")

        with caplog.at_level(logging.WARNING):
            await middleware.awrap_model_call(_request(primary), handler)  # 撞死 → 开闸
            clock.advance(60)
            mode[0] = "bubble"
            with pytest.raises(GraphBubbleUp):  # 控制流异常不被兜底吸收
                await middleware.awrap_model_call(_request(primary), handler)
            mode[0] = "ok"
            out = await middleware.awrap_model_call(_request(primary), handler)  # 还能再探

        assert tried == [
            "glm-5.3-flash", "deepseek-v4-pro",  # 第 1 轮：撞死 + 兜底接手
            "glm-5.3-flash",  # 第 2 轮：探针被中断
            "glm-5.3-flash",  # 第 3 轮：还探得到（标志已放掉）
        ]
        assert [m.content for m in out.result] == ["主导恢复了"]
        assert "state=closed" in _circuit_logs(caplog)[-1].getMessage()

    async def test_cancelling_a_probe_releases_it_for_the_next_request(self, monkeypatch):
        clock = _Clock()
        monkeypatch.setattr(fallback_module, "_now", clock)
        middleware = self._middleware(threshold=1)
        primary = _model("glm-5.3-flash")
        await middleware.awrap_model_call(
            _request(primary), self._handler([], primary_fails=[True]),
        )
        clock.advance(60)
        entered = asyncio.Event()

        async def blocked(request: ModelRequest) -> ModelResponse:
            assert request.model is primary
            entered.set()
            await asyncio.Future()
            raise AssertionError("probe should have been cancelled")

        probe = asyncio.create_task(middleware.awrap_model_call(_request(primary), blocked))
        await asyncio.wait_for(entered.wait(), timeout=2)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe

        result = await middleware.awrap_model_call(
            _request(primary), self._handler([], primary_fails=[False]),
        )
        assert result.result[0].content == "主导恢复了"

    def test_circuit_key_separates_users_backends_and_models(self):
        primary = _model("primary")
        other_endpoint = init_chat_model(
            model="primary", model_provider="openai", api_key="dummy",
            base_url="https://other.test/v1",
        )
        assert len({
            _circuit_key(primary, 1), _circuit_key(primary, 2),
            _circuit_key(other_endpoint, 1), _circuit_key(_model("other"), 1),
        }) == 4


# -- 兜底模型怎么挑（llm.build_fallback）------------------------------------


def _settings(**over: Any) -> Settings:
    """把「模型配置」那几行显式造出来（2026-10-15 起没有 .env 出厂默认，只能给行）。

    兜底那一行故意配成 **kimi**（主控 review/reviewer 也在 kimi 上，用来验「与主模型同一套
    就跳过」那条），模型名 / 温度 / 窗口都是可辨认的假值。
    """
    base: dict[str, Any] = {
        "agent_models": {
            "qa": ModelConfig(
                model="gpt-6-luna", api_key="k-gpt", base_url="https://gpt.example/v1"
            ),
            "plan": ModelConfig(
                model="glm-5.3-flash", api_key="k-glm", base_url="https://glm.example/v1"
            ),
            "review": ModelConfig(
                model="kimi-k2.6",
                api_key="k-kimi",
                base_url="https://kimi.example/v1",
                temperature=1,
            ),
            "coding": ModelConfig(
                model="glm-5.3-flash", api_key="k-glm", base_url="https://glm.example/v1"
            ),
            "coder": ModelConfig(
                model="deepseek-v4-pro",
                api_key="k-deepseek",
                base_url="https://ds.example/v1",
                context_window=1_048_576,
            ),
            "fallback": ModelConfig(
                model="deepseek-v4-pro",
                api_key="k-deepseek",
                base_url="https://ds.example/v1",
                context_window=1_048_576,
            ),
        }
    }
    base.update(over)
    return Settings(**base)


class TestBuildFallback:
    def test_takes_the_fallback_rows_own_config(self):
        """温度 / 窗口取**兜底那一行**的：不能沿用主导模型的（kimi 收了 0.3 会 400）。"""
        model = build_fallback(_settings(), role="reviewer")  # reviewer 主导是 kimi

        assert model is not None
        assert model.model_name == "deepseek-v4-pro"
        assert model.temperature == 0.3  # 兜底那一行的口径，不是主导 kimi 的 1
        assert model.profile == {"max_input_tokens": 1_048_576}

    def test_no_fallback_when_the_role_already_runs_on_it(self):
        assert build_fallback(_settings(), role="coder") is None

    def test_without_the_fallback_row_the_feature_is_off(self):
        rows = {
            key: value
            for key, value in _settings().agent_models.items()
            if key != "fallback"
        }

        assert build_fallback(_settings(agent_models=rows), role="reviewer") is None

    def test_unregistered_role_fails_loudly(self):
        with pytest.raises(ValueError, match="未登记的角色"):
            build_fallback(_settings(), role="nobody")

    def test_half_configured_row_degrades_instead_of_breaking(
        self, caplog: pytest.LogCaptureFixture
    ):
        """兜底是降级功能：配坏了就告警 + 没兜底，不该把整场会话的构建拖死。"""
        rows = dict(_settings().agent_models)
        rows["fallback"] = ModelConfig(model="deepseek-v4-pro", api_key="", base_url="")

        with caplog.at_level(logging.WARNING):
            assert build_fallback(_settings(agent_models=rows), role="reviewer") is None

        assert [r for r in caplog.records if "兜底模型" in r.getMessage()]


# -- 装配 --------------------------------------------------------------------


class TestWiring:
    def test_build_agent_mounts_the_fallback_inside_the_policy_chain(self, monkeypatch):
        captured: dict[str, Any] = {}
        monkeypatch.setattr(graph_module, "create_deep_agent", lambda **kw: captured.update(kw))
        model = _model("glm-5.3-flash")
        stack = graph_middleware(
            MAIN_AGENT, model, fallback_model_for=lambda role, user_id: _model("deepseek-v4-pro"),
        )
        build_agent(
            model=model, backend=None, tools=[], store=None, checkpointer=None,
            system_prompt="SYS", middleware=stack,
        )

        assert captured["middleware"] is stack
        fallback, reasoning, usage, audit, execution_log, retry = stack[-6:]
        assert isinstance(fallback, FallbackMiddleware)
        assert (fallback._role, fallback._agent) == (ORCHESTRATE_FORM, MAIN_AGENT)
        assert isinstance(reasoning, ReasoningHistoryMiddleware)
        assert isinstance(usage, StreamUsageMiddleware)
        assert isinstance(audit, ExecutionModelAuditMiddleware)
        assert isinstance(execution_log, LoggingMiddleware)
        assert isinstance(retry, ModelRetryMiddleware)

    def test_build_agent_without_a_fallback_only_logs(self):
        model = _model("glm-5.3-flash")
        stack = graph_middleware(MAIN_AGENT, model)

        assert not any(isinstance(item, FallbackMiddleware) for item in stack)
        assert isinstance(stack[-7], HistoryRepairMiddleware)
        assert isinstance(stack[-6], TodoBindingMiddleware)
        assert isinstance(stack[-5], ReasoningHistoryMiddleware)
        assert isinstance(stack[-4], StreamUsageMiddleware)
        assert isinstance(stack[-3], ExecutionModelAuditMiddleware)
        assert isinstance(stack[-2], LoggingMiddleware)
        assert isinstance(stack[-1], ModelRetryMiddleware)

    def test_subagents_take_a_fallback_each(self):
        fallback_model = _model("deepseek-v4-pro")
        specs = build_subagents(
            tools_by_role={"planner": [], "coder": []},
            model_for=lambda role: _model("glm-5.3-flash"),
            middleware_for=lambda role, model: graph_middleware(
                role, model, fallback_model_for=lambda name, user_id: fallback_model if name == "planner" else None,
            ),
        )

        by_name = {spec["name"]: spec for spec in specs}
        fallback, reasoning, usage, audit, execution_log, retry = by_name["planner"]["middleware"][-6:]
        assert isinstance(fallback, FallbackMiddleware)
        assert (fallback._role, fallback._agent) == ("planner", "planner")
        assert isinstance(reasoning, ReasoningHistoryMiddleware)
        assert isinstance(usage, StreamUsageMiddleware)
        assert isinstance(audit, ExecutionModelAuditMiddleware)
        assert isinstance(execution_log, LoggingMiddleware)
        assert isinstance(retry, ModelRetryMiddleware)
        assert not any(
            isinstance(m, FallbackMiddleware) for m in by_name["coder"]["middleware"]
        )
