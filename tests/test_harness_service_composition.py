"""The facade shares components, never per-turn accounting."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ai_coding_harness.config import Settings
from ai_coding_harness.observability.run_log import INTENT_ACTOR
from ai_coding_harness.server.intent import SOURCE_LLM, IntentDecision
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.server.turn import chat as chat_module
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
        return IntentDecision("qa", SOURCE_LLM, "test")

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
    settings = Settings(_env_file=None, intent_history_turns=0, intent_llm_enabled=False)
    service = HarnessService(
        settings=settings,
        manager=SimpleNamespace(
            settings_for=lambda _: settings,
            ensure_runtime=ensure_runtime,
            get_agent=build_agent,
            thread_id=lambda s: s.public_id,
        ),
        database=SimpleNamespace(session=session),
    )
    monkeypatch.setattr(service._clarifications, "clear", AsyncMock())
    monkeypatch.setattr(service._records, "record", AsyncMock())
    monkeypatch.setattr(service._records, "name_session", AsyncMock())

    def chat(id, message):
        return service.chat(
            SimpleNamespace(
                db_id=id,
                public_id=f"session-{id}",
                title=None,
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
            assert [event["type"] for event in frames] == ["ai", "usage", "done"]
            assert frames[1]["usage"]["totals"]["input"] == tokens + 2
    assert accumulators["请求甲"] is not accumulators["请求乙"]


async def test_chat_turn_adds_inherited_messages_only_before_child_has_a_checkpoint(monkeypatch):
    @asynccontextmanager
    async def db_session():
        yield None

    inputs = []

    class Agent(FakeAgent):
        async def astream_events(self, graph_input, **kwargs):
            inputs.append(graph_input)
            return await super().astream_events(graph_input, **kwargs)

    parent_reply = {"role": "assistant", "content": "原会话的回复"}
    agent = Agent([])
    agent.aget_state = AsyncMock(side_effect=[
        SimpleNamespace(values={}),
        SimpleNamespace(values={"messages": [parent_reply]}),
    ])
    runtime = SimpleNamespace(backend=None)
    settings = Settings(_env_file=None)
    manager = SimpleNamespace(
        settings_for=lambda _: settings,
        ensure_runtime=AsyncMock(return_value=runtime),
        get_agent=lambda *_args: agent,
        thread_id=lambda session: session.public_id,
    )
    database = SimpleNamespace(session=db_session)
    service = HarnessService(settings=settings, manager=manager, database=database)
    child = SimpleNamespace(db_id=2, public_id="child", repo=None, title="已有标题")
    inherited = AsyncMock(return_value=[parent_reply])
    monkeypatch.setattr(chat_module, "inherited_checkpoint_messages", inherited)
    monkeypatch.setattr(service._intents, "detect", AsyncMock(return_value=IntentDecision("qa", SOURCE_LLM, "")))
    monkeypatch.setattr(service._clarifications, "clear", AsyncMock())
    monkeypatch.setattr(service._records, "record", AsyncMock())
    monkeypatch.setattr(service._records, "name_session", AsyncMock())

    for message in ("第一次提问", "第二次提问"):
        frames = [frame async for frame in service.chat(child, message)]
        assert frames[-1] == {"type": "done"}
        assert all(frame["type"] != "error" for frame in frames)

    service._records.name_session.assert_not_awaited()
    assert inputs == [
        {"messages": [parent_reply, {"role": "user", "content": "第一次提问"}]},
        {"messages": [{"role": "user", "content": "第二次提问"}]},
    ]
    assert all(awaited.args == (database, manager, child.db_id) for awaited in inherited.await_args_list)
    assert [awaited.args[0] for awaited in agent.aget_state.await_args_list] == [
        {"configurable": {"thread_id": "child"}},
        {"configurable": {"thread_id": "child"}},
    ]
