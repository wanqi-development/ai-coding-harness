"""One model call classifies the current request and validates plain JSON."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from ai_coding_harness.server.intent import SOURCE_CLARIFY, SOURCE_LLM, TASK_TYPES, detect_intent


@pytest.mark.parametrize("intent", TASK_TYPES)
async def test_model_selects_each_intent_from_plain_json(intent):
    model = AsyncMock()
    model.ainvoke.return_value = AIMessage(
        content=f'{{"intent":"{intent}","reason":"按对话判断"}}',
        usage_metadata={"input_tokens": 21, "output_tokens": 8, "total_tokens": 29},
    )
    usage = {}
    decision = await detect_intent(
        '继续吧，示例命令是 git push', model=model, usage=usage, previous_intent="plan",
        dialogue=[{"role": "assistant", "content": "是否继续完善方案？"}],
    )
    assert (decision.intent, decision.source) == (intent, SOURCE_LLM)
    assert usage == {"input": 21, "output": 8, "calls": 1}
    model.ainvoke.assert_awaited_once()
    prompt, context = model.ainvoke.await_args.args[0]
    assert all(kind in prompt.content for kind in TASK_TYPES)
    assert "只返回一个 JSON" in prompt.content
    assert "继续完善方案" in context.content
    assert "上一轮判定：plan" in context.content


@pytest.mark.parametrize("reply", [
    '{"intent":"clarify","reason":"需要核对语境"}',
    '{"intent":"unknown","reason":"无法识别"}',
    '{"intent":"coding","reason":"变更","confidence":0.8}',
    'coding',
])
async def test_ambiguous_or_invalid_results_go_to_qa(reply):
    model = AsyncMock()
    model.ainvoke.return_value = AIMessage(content=reply)
    decision = await detect_intent("继续", model=model)
    assert decision.intent == "qa" and decision.source == SOURCE_CLARIFY
    assert decision.needs_clarification


async def test_timeout_or_absent_model_does_not_guess_from_keywords():
    async def stall(*_):
        await asyncio.sleep(1)

    model = AsyncMock()
    model.ainvoke.side_effect = stall
    for decision in (
        await detect_intent("开始实施"),
        await detect_intent("开始实施", model=model, timeout=0.001),
    ):
        assert decision.intent == "qa" and decision.needs_clarification
