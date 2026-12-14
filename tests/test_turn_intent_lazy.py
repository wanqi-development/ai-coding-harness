"""Turn intent must initialize only the configured decider."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from ai_coding_harness.agent.turn_state import TurnAccounting
from ai_coding_harness.server.intent import IntentDecision
from ai_coding_harness.server.turn import intent as intent_module
from ai_coding_harness.server.turn.intent import TurnContext, TurnIntent


class Probe(TurnIntent):
    def __init__(self) -> None:
        self._settings = SimpleNamespace(intent_timeout_seconds=1.0)
        self.jev_calls = 0
        self.classifier_calls = 0

    def _jev_for(self, user_id: int | None):
        self.jev_calls += 1
        return object()

    def _classifier_for(self, user_id: int | None):
        self.classifier_calls += 1
        return object()


@pytest.mark.parametrize(
    ("mode", "expected_jev", "expected_classifier"),
    [("llm", 0, 1), ("jev", 1, 0)],
)
async def test_only_the_selected_decider_is_initialized(
    monkeypatch, mode: str, expected_jev: int, expected_classifier: int
) -> None:
    monkeypatch.setattr(intent_module, "intent_mode_for", lambda settings, user_id: mode)

    async def fake_detect(*args: Any, **kwargs: Any) -> IntentDecision:
        return IntentDecision("qa", "fallback")

    monkeypatch.setattr(intent_module, "detect_intent", fake_detect)
    service = Probe()

    await service.detect("你好", context=TurnContext(), user_id=1, accounting=TurnAccounting())

    assert service.jev_calls == expected_jev
    assert service.classifier_calls == expected_classifier


async def test_handoff_rejudge_reuses_context_without_initializing_jev(monkeypatch) -> None:
    context = TurnContext(previous_intent="coding", dialogue=[{"role": "assistant", "content": "继续验收吗？"}])
    monkeypatch.setattr(intent_module, "intent_mode_for", lambda settings, user_id: "jev")

    async def fake_detect(*args: Any, **kwargs: Any) -> IntentDecision:
        assert kwargs["jev"] is None
        assert kwargs["force_llm"] is True
        assert kwargs["previous_intent"] == context.previous_intent
        assert kwargs["dialogue"] is context.dialogue
        return IntentDecision("qa", "fallback")

    monkeypatch.setattr(intent_module, "detect_intent", fake_detect)
    service = Probe()

    await service.rejudge("换一种做法", context=context, accounting=TurnAccounting())

    assert service.jev_calls == 0
    assert service.classifier_calls == 1
