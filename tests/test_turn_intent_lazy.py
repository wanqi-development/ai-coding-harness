from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from ai_coding_harness.agent.turn_context import TurnAccounting, TurnRequest
from ai_coding_harness.server.turn import intent as intent_module
from ai_coding_harness.server.turn.intent import TurnIntent


async def test_classifier_constructed_once_and_reuses_dialogue(monkeypatch):
    build = Mock(return_value=object())
    classify = AsyncMock()
    monkeypatch.setattr(intent_module, "build_classifier_model", build)
    monkeypatch.setattr(intent_module, "detect_intent", classify)
    settings = SimpleNamespace(intent_llm_enabled=True, intent_timeout_seconds=2)
    service = TurnIntent(settings=settings, database=None)
    dialogue = [{"role": "assistant", "content": "是否继续验收？"}]
    context = TurnRequest(previous_intent="coding", dialogue=dialogue)
    for _ in range(2):
        await service.detect("继续", context, user_id=1, accounting=TurnAccounting())
    build.assert_called_once_with(settings, user_id=1)
    assert classify.await_count == 2
    assert classify.await_args.kwargs["dialogue"] is dialogue
    assert classify.await_args.kwargs["previous_intent"] == "coding"
