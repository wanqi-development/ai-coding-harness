import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx
import httpx2
import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from ai_coding_harness.agent.chat_model import ReasoningContentChatOpenAI
from ai_coding_harness.agent.llm import build_classifier_model, build_model
from ai_coding_harness.agent.middleware.stream_usage import (
    StreamUsageMiddleware,
    reset_stream_usage_cache,
)
from ai_coding_harness.agent.middleware.summarization import build_summarization
from ai_coding_harness.agent.tokens import model_observation
from ai_coding_harness.agent.tokens.model_observation import (
    ObservedChatAnthropic,
    ObservedChatOpenAI,
)
from ai_coding_harness.agent.tokens.recorder import Attempt, logical_call, record_preflight
from ai_coding_harness.agent.tokens.snapshots import freeze_request
from ai_coding_harness.agent.tokens.usage import StreamUsage, normalize_usage
from ai_coding_harness.config import ModelConfig, Settings

_MODEL = "demo"
_URL = "https://gateway.test/v1"
_USAGE = {"prompt_tokens": 10000, "completion_tokens": 2, "total_tokens": 10002}
_SECRET = "sample-private-message"


def _records(caplog):
    return [
        json.loads(record.message.removeprefix("TOKEN_USAGE_SHADOW "))
        for record in caplog.records
        if record.message.startswith("TOKEN_USAGE_SHADOW {")
    ]


def _completion(*, model=_MODEL, usage=_USAGE):
    return {
        "id": "test",
        "model": model,
        "object": "chat.completion",
        "created": 0,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
        "usage": usage,
    }


def _chunk(*, choices=None, usage=None, model=_MODEL):
    return {
        "id": "test",
        "model": model,
        "object": "chat.completion.chunk",
        "created": 0,
        "choices": choices or [],
        "usage": usage,
    }


def _sse(events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _openai(client, **kwargs):
    return ObservedChatOpenAI(
        model=_MODEL,
        api_key="secret-key",
        base_url=_URL,
        http_async_client=client,
        max_retries=0,
        **kwargs,
    )


@pytest.fixture(autouse=True)
def shadow_logging(caplog):
    caplog.set_level(logging.INFO, logger="ai_coding_harness.agent.tokens.recorder")


async def test_cumulative_stream_usage_does_not_modify_messages_or_request(caplog):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        events = [
            _chunk(choices=[{"index": 0, "delta": {"role": "assistant", "content": "ok"}}]),
            _chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
            _chunk(usage=_USAGE),
            _chunk(usage=_USAGE),
        ]
        return httpx.Response(200, text=_sse(events), headers={"content-type": "text/event-stream"})

    async with _client(handler) as client:
        model = _openai(client, streaming=True, stream_usage=True)
        legacy = ReasoningContentChatOpenAI(
            model=_MODEL,
            api_key="secret-key",
            base_url=_URL,
            http_async_client=client,
            max_retries=0,
            streaming=True,
            stream_usage=True,
        )
        await model.ainvoke(_SECRET)
        old_response = await legacy.ainvoke(_SECRET)
    assert requests[0] == requests[1]
    assert old_response.usage_metadata["input_tokens"] == 20000
    assert len(requests) == 2
    (sample,) = _records(caplog)
    assert sample["usage"]["input_tokens"] == 10000
    assert sample["chunk_input_sum"] == 20000
    assert sample["usage_chunks"] == 2
    assert sample["eligible"]
    assert sample["counting_version"] == "serialized-context-approx-v1"
    assert sample["estimate"]["raw_tokens"] > 0
    assert sample["estimate"]["calibrated_tokens"] == sample["estimate"]["raw_tokens"]
    assert _SECRET not in json.dumps(sample)
    assert "secret-key" not in json.dumps(sample)
    assert _URL not in json.dumps(sample)


@pytest.mark.parametrize("changed", [False, True])
async def test_preflight_match_is_reported_without_logging_fingerprints(caplog, changed):
    async with _client(lambda _: httpx.Response(200, json=_completion())) as client:
        model = _openai(client)
        request = ModelRequest(
            model=model,
            messages=[HumanMessage(content=_SECRET)],
            system_message=SystemMessage(content="system with skills"),
        )

        with logical_call("agent"):
            record_preflight(
                {"history_tokens": 2000, "budget": 9000},
                compacted=False,
                request=request,
                input_limit=10000,
                emergency_threshold=0.85,
            )
            sent = request.override(system_message=SystemMessage(content="changed")) if changed else request
            await model.ainvoke([sent.system_message, *sent.messages])
    (sample,) = _records(caplog)
    assert sample["preflight_matches"] is not changed
    assert sample["preflight"]["input_limit"] == 10000
    assert "fingerprint" not in json.dumps(sample)
    assert _SECRET not in json.dumps(sample)


async def test_incomplete_usage_stream_is_ineligible(caplog):
    def handler(_):
        events = [_chunk(choices=[{"index": 0, "delta": {"content": "partial"}}], usage=_USAGE)]
        return httpx.Response(200, text=_sse(events))

    async with _client(handler) as client:
        chunks = [chunk async for chunk in _openai(client).astream("hi")]
    assert any(chunk.content == "partial" for chunk in chunks)
    (sample,) = _records(caplog)
    assert not sample["eligible"]
    assert sample["usage"] is None
    assert sample["chunk_input_sum"] == 10000


async def test_cancelled_stream_is_ineligible(caplog):
    async def reply():
        yield (
            _sse([_chunk(choices=[{"index": 0, "delta": {"content": "partial"}}])])
            .split("data: [DONE]")[0]
            .encode()
        )
        await asyncio.Future()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            async for part in reply():
                yield part

    async with _client(lambda _: httpx.Response(200, stream=Stream())) as client:
        stream = _openai(client)._astream([HumanMessage(content="hi")])
        assert (await anext(stream)).message.content == "partial"
        await stream.aclose()
    (sample,) = _records(caplog)
    assert sample["skip_reason"] == "cancelled"


async def test_retry_and_fallback_only_count_success_once(caplog):
    def handler(request):
        sent = json.loads(request.content)
        if sent["model"] == _MODEL:
            return httpx.Response(500, json={"error": {"message": "primary failed"}})
        return httpx.Response(200, json=_completion(model="fallback"))

    async with _client(handler) as client:
        primary = _openai(client).with_retry(stop_after_attempt=2, wait_exponential_jitter=False)
        fallback = _openai(client).model_copy(update={"model_name": "fallback"})
        with logical_call("agent"):
            record_preflight({"history_tokens": 7, "budget": 50}, compacted=False)
            output = await primary.with_fallbacks([fallback]).ainvoke(_SECRET)
    assert output.content == "ok"
    samples = _records(caplog)
    assert len(samples) == 3
    assert len({sample["attempt_id"] for sample in samples}) == 3
    assert len({sample["logical_call_id"] for sample in samples}) == 1
    assert [sample["skip_reason"] for sample in samples] == ["failed", "failed", None]
    assert samples[-1]["resolved_model"] == "fallback"
    assert samples[-1]["preflight"]["history_tokens"] == 7


async def test_responses_non_stream_uses_actual_protocol_and_wire_estimate(caplog):
    def handler(request):
        assert request.url.path.endswith("/responses")
        payload = json.loads(request.content)
        assert "input" in payload
        assert not any(item.get("type") == "reasoning" for item in payload["input"])
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "model": _MODEL,
                "status": "completed",
                "output": [],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "usage": {"input_tokens": 24, "output_tokens": 0, "total_tokens": 24},
            },
        )

    async with _client(handler) as client:
        await _openai(client, use_responses_api=True).ainvoke("hi")
    (sample,) = _records(caplog)
    assert sample["endpoint_type"] == "responses"
    assert sample["usage"]["input_tokens"] == 24
    assert sample["eligible"]


@pytest.mark.parametrize("status,eligible", [("completed", True), ("incomplete", False)])
async def test_responses_stream_terminal_status_controls_eligibility(caplog, status, eligible):
    def handler(_):
        response = {
            "id": "resp_test",
            "object": "response",
            "created_at": 0,
            "model": _MODEL,
            "status": status,
            "output": [],
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
            "usage": {"input_tokens": 24, "output_tokens": 0, "total_tokens": 24},
        }
        event = {"type": f"response.{status}", "response": response, "sequence_number": 2}
        return httpx.Response(200, text=_sse([event, event]))

    async with _client(handler) as client:
        _ = [part async for part in _openai(client, use_responses_api=True).astream("hi")]
    (sample,) = _records(caplog)
    assert sample["endpoint_type"] == "responses"
    assert sample["usage"]["input_tokens"] == 24
    assert sample["chunk_input_sum"] == 48
    assert sample["eligible"] is eligible


async def test_provider_overflow_summary_and_resend_get_separate_snapshots(caplog, monkeypatch):
    requests = []

    def dispatch(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "context_length_exceeded",
                        "message": "context_length_exceeded",
                    }
                },
            )
        return httpx.Response(200, json=_completion())

    async def handler(request):
        return ModelResponse(result=[await request.model.ainvoke(request.messages)])

    async with _client(dispatch) as client:
        model = _openai(client)
        model.profile = {"max_input_tokens": 20000}
        middleware = build_summarization(model, SimpleNamespace(), Settings(_env_file=None))
        monkeypatch.setattr(
            middleware, "_aoffload_inline_media", AsyncMock(side_effect=lambda _, msgs: (msgs, 0))
        )
        monkeypatch.setattr(
            middleware,
            "_aoffload_to_backend",
            AsyncMock(return_value="/conversation_history/test.md"),
        )
        messages = [HumanMessage(content="甲" * 4000) for _ in range(4)]
        with logical_call("agent"):
            request = ModelRequest(model=model, messages=messages, state={"messages": messages})
            result = await middleware.awrap_model_call(request, handler)

    assert result.model_response.result[0].content == "ok"
    first, summary, resend = _records(caplog)
    assert first["logical_call_id"] == resend["logical_call_id"] != summary["logical_call_id"]
    assert len({first["attempt_id"], summary["attempt_id"], resend["attempt_id"]}) == 3
    assert first["skip_reason"] == "failed"
    assert summary["call_kind"] == "summary" and summary["preflight"] is None
    assert first["preflight"]["compacted"] is False and resend["preflight"]["compacted"] is True
    assert resend["preflight"]["estimate"]["raw_tokens"] == resend["estimate"]["raw_tokens"]
    assert resend["raw_tokens"] < first["raw_tokens"]


async def test_native_anthropic_counts_cache_once(caplog, monkeypatch):
    def handler(request):
        assert request.url.path.endswith("/messages")
        return httpx2.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "model": _MODEL,
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 2,
                    "cache_creation_input_tokens": 5,
                    "cache_read_input_tokens": 101,
                },
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        sdk = anthropic.AsyncAnthropic(api_key="key", base_url=_URL, http_client=client)
        monkeypatch.setattr(ObservedChatAnthropic, "_async_client", property(lambda _: sdk))
        model = ObservedChatAnthropic(model=_MODEL, api_key="key", base_url=_URL)
        assert (await model.ainvoke("hi")).content == "ok"
    (sample,) = _records(caplog)
    assert sample["endpoint_type"] == "anthropic"
    assert sample["usage"]["input_tokens"] == 118
    assert sample["usage"]["cached_input_tokens"] == 101
    assert sample["eligible"]


async def test_stream_usage_rejection_creates_a_separate_attempt(caplog):
    reset_stream_usage_cache()
    sent = []

    def dispatch(request):
        payload = json.loads(request.content)
        sent.append(payload)
        if payload.get("stream_options"):
            return httpx.Response(400, json={"error": {"message": "unsupported stream_options"}})
        return httpx.Response(
            200,
            text=_sse(
                [
                    _chunk(
                        choices=[{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]
                    ),
                ]
            ),
        )

    async def handler(request):
        return ModelResponse(result=[await request.model.ainvoke(request.messages)])

    try:
        async with _client(dispatch) as client:
            model = _openai(client, streaming=True, stream_usage=True)
            request = ModelRequest(model=model, messages=[HumanMessage(content="hi")])
            with logical_call("agent"):
                result = await StreamUsageMiddleware().awrap_model_call(request, handler)
        assert result.result[0].content == "ok"
        assert sent[0]["stream_options"] == {"include_usage": True}
        assert "stream_options" not in sent[1]
        first, second = _records(caplog)
        assert first["logical_call_id"] == second["logical_call_id"]
        assert first["attempt_id"] != second["attempt_id"]
        assert (first["skip_reason"], second["skip_reason"]) == ("failed", "missing_usage")
    finally:
        reset_stream_usage_cache()


async def test_concurrent_and_nested_calls_keep_distinct_snapshots(caplog):
    async def handler(request):
        await asyncio.sleep(0)
        payload = json.loads(request.content)
        assert payload["messages"]
        return httpx.Response(200, json=_completion())

    async with _client(handler) as client:
        model = _openai(client)

        async def run(history):
            with logical_call("agent"):
                record_preflight({"history_tokens": history, "budget": 90}, compacted=False)
                with logical_call("summary"):
                    await model.ainvoke("summary input")
                record_preflight({"history_tokens": history, "budget": 90}, compacted=True)
                await model.ainvoke("updated history")

        await asyncio.gather(run(10), run(20))
    samples = _records(caplog)
    assert len({sample["logical_call_id"] for sample in samples}) == 4
    assert sorted(
        sample["preflight"]["history_tokens"]
        for sample in samples
        if sample["call_kind"] == "agent"
    ) == [10, 20]
    assert all(
        sample["preflight"]["compacted"] for sample in samples if sample["call_kind"] == "agent"
    )
    assert all(
        sample["preflight"] is None for sample in samples if sample["call_kind"] == "summary"
    )


async def test_capture_error_does_not_resend_or_fail_model(caplog, monkeypatch):
    attempts = 0

    def handler(_):
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json=_completion())

    def fail(*_):
        raise ValueError("sensitive payload")

    monkeypatch.setattr(model_observation, "freeze_request", fail)
    async with _client(handler) as client:
        assert (await _openai(client).ainvoke("hi")).content == "ok"
    assert attempts == 1
    assert _records(caplog) == []
    assert "sensitive payload" not in caplog.text


@pytest.mark.parametrize(
    "usage,model,reason",
    [
        (None, _MODEL, "missing_usage"),
        (_USAGE, "unverified-alias", "unverified_model"),
    ],
)
async def test_missing_usage_and_unverified_alias_are_skipped(caplog, usage, model, reason):
    async with _client(
        lambda _: httpx.Response(200, json=_completion(model=model, usage=usage))
    ) as client:
        await _openai(client).ainvoke("hi")
    (sample,) = _records(caplog)
    assert sample["skip_reason"] == reason


def test_duplicate_finish_is_idempotent(caplog):
    model = ReasoningContentChatOpenAI(model=_MODEL, api_key="key", base_url=_URL)
    attempt = Attempt(streaming=False)
    attempt.snapshot = freeze_request(model, model._get_request_payload("hi"), "chat_completions")
    attempt.response_complete = True
    attempt.finish(normalize_usage(_USAGE, "chat_completions"))
    attempt.finish(normalize_usage(_USAGE, "chat_completions"))
    assert len(_records(caplog)) == 1


def test_shadow_models_include_classifier_without_compaction():
    config = ModelConfig(model=_MODEL, api_key="key", base_url=_URL)
    settings = Settings(
        _env_file=None,
        context_summary_enabled=False,
        token_estimation_mode="shadow",
        agent_models={"qa": config, "classifier": config},
    )
    classifier = build_classifier_model(settings)
    assert isinstance(classifier, ObservedChatOpenAI)
    assert classifier.streaming is False
    assert isinstance(build_model(settings, role="qa"), ObservedChatOpenAI)
    assert (
        type(
            build_classifier_model(settings.model_copy(update={"token_estimation_mode": "legacy"}))
        )
        is ReasoningContentChatOpenAI
    )


def test_snapshot_counts_final_sections_and_flags_multimodal():
    model = ReasoningContentChatOpenAI(model=_MODEL, api_key="key", base_url=_URL)
    payload = {
        "model": _MODEL,
        "messages": [
            {"role": "developer", "content": "系统要求"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "image"}}]},
        ],
        "tools": [{"type": "function", "function": {"name": "demo"}}],
        "response_format": {"type": "json_object"},
    }
    snap = freeze_request(model, payload, "chat_completions")
    assert snap.skip_reason == "unsupported_content"
    assert snap.raw_tokens == sum(snap.component_tokens.values())
    assert all(snap.component_tokens[k] for k in ("system", "history", "tools", "schema"))
    cleaned = model._get_request_payload(
        [AIMessage(content="answer", additional_kwargs={"reasoning_content": _SECRET})]
    )
    assert _SECRET not in json.dumps(cleaned)


@pytest.mark.parametrize(
    "source,data,expected",
    [
        (
            "chat_completions",
            {"prompt_tokens": 50, "prompt_tokens_details": {"cached_tokens": 40}},
            50,
        ),
        ("chat_completions", {"prompt_tokens": 50, "prompt_cache_hit_tokens": 25}, 50),
        ("responses", {"input_tokens": 50, "input_tokens_details": {"cached_tokens": 40}}, 50),
        ("gemini", {"promptTokenCount": 50, "cachedContentTokenCount": 40}, 50),
        ("dashscope", {"input_tokens": 50, "output_tokens": 100}, 50),
        (
            "anthropic",
            {"input_tokens": 50, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 20},
            80,
        ),
        ("langchain", {"input_tokens": True}, None),
        ("unknown", {"input_tokens": 50}, None),
    ],
)
def test_protocol_usage(source, data, expected):
    assert normalize_usage(data, source).input_tokens == expected


def test_incremental_stream_usage_only_updates_on_terminal():
    stream = StreamUsage(incremental=True)
    stream.observe(normalize_usage({"input_tokens": 6000}, "langchain"), terminal=False)
    assert stream.final is None
    stream.observe(normalize_usage({"input_tokens": 4000}, "langchain"), terminal=True)
    assert stream.final.input_tokens == 10000
