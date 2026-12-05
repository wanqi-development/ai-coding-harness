"""The facade shares components, never per-turn accounting."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ai_coding_harness.config import Settings
from ai_coding_harness.observability.run_log import INTENT_ACTOR
from ai_coding_harness.server.intent import SOURCE_KEYWORD, IntentDecision
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.server.turn import intent as intent_module
from ai_coding_harness.server.turn import usage as usage_module
from ai_coding_harness.tools.git import GiteeRepo
from tests.v3_events import FakeAgent, message_finish


async def test_overlapping_chats_do_not_share_intent_usage_or_live_throttle(monkeypatch):
    both_started = asyncio.Event()
    accumulators = {}

    async def classify(message, *, usage, **kwargs):
        tokens = {"请求甲": 10, "请求乙": 200}[message]
        usage.update(input=tokens, output=1, calls=1)
        accumulators[message] = usage
        if len(accumulators) == 2:
            both_started.set()
        await both_started.wait()
        return IntentDecision("qa", SOURCE_KEYWORD, "test")

    @asynccontextmanager
    async def session():
        yield None

    async def ensure_runtime(_session):
        return SimpleNamespace(backend=None)

    def build_agent(_runtime, _session, _profile):
        return FakeAgent([message_finish(usage={"input_tokens": 1, "output_tokens": 1})] * 2)

    monkeypatch.setattr(intent_module, "detect_intent", classify)
    # Keep both runs in the same throttle window without changing asyncio's clock.
    monkeypatch.setattr(usage_module, "time", SimpleNamespace(monotonic=lambda: 10.0))
    service = HarnessService(
        settings=Settings(_env_file=None, intent_history_turns=0, intent_llm_enabled=False),
        manager=SimpleNamespace(
            ensure_runtime=ensure_runtime,
            get_agent=build_agent,
            thread_id=lambda s: s.public_id,
        ),
        database=SimpleNamespace(session=session),
    )
    monkeypatch.setattr(service._clarifications, "clear", AsyncMock())
    monkeypatch.setattr(service._executor._records, "record", AsyncMock())
    monkeypatch.setattr(service._executor._records, "name_session", AsyncMock())

    def chat(id, message):
        return service.chat(
            SimpleNamespace(
                db_id=id,
                public_id=f"session-{id}",
                repo=GiteeRepo(owner="team", repo="app", token=""),
            ),
            message,
        )

    async with aclosing(chat(1, "请求甲")) as a, aclosing(chat(2, "请求乙")) as b:
        initial = await asyncio.wait_for(asyncio.gather(anext(a), anext(b)), timeout=2)
        assert [event["type"] for event in initial] == ["usage", "usage"]
        assert [event["usage"]["by_actor"][INTENT_ACTOR]["input"] for event in initial] == [10, 200]

        for stream, tokens in ((a, 10), (b, 200)):
            frames = [event async for event in stream]
            # The second graph event is throttled; the final usage frame is not.
            assert [event["type"] for event in frames] == ["usage", "done"]
            assert frames[0]["usage"]["totals"]["input"] == tokens + 2
    assert accumulators["请求甲"] is not accumulators["请求乙"]
