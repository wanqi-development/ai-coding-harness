"""Tests for mixed-language context token estimates."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from ai_coding_harness.agent.middleware import context_tokens

#: 一段纯 ASCII 的代码样本（判「非中文那一档」用；刻意不带中文注释，否则比例会被带偏）
_CODE = "def f(x):\n    return x * 2\n\n\n" * 60


def _steps(count: int, *, chars: int = 4000) -> list[BaseMessage]:
    """造 ``count`` 轮「模型调一次工具 → 工具返回一大段」的历史。"""
    messages: list[BaseMessage] = []
    for index in range(count):
        call_id = f"c{index}"
        messages.append(
            AIMessage(
                content="",
                tool_calls=[
                    {"id": call_id, "name": "read_file", "args": {"path": f"/p/{index}.java"}}
                ],
            )
        )
        messages.append(ToolMessage(content="甲" * chars, tool_call_id=call_id, name="read_file"))
    return messages


class TestTheCounter:
    def test_the_counter_uses_the_chinese_rate_on_chinese(self):
        """纯中文按 1.6 字符/token 估 —— 上游默认 4.0 是英文口径，会低估约 2.5 倍。"""
        messages = _steps(1)

        assert context_tokens.effective_chars_per_token(messages) == pytest.approx(
            context_tokens.CJK_CHARS_PER_TOKEN, abs=0.05
        )
        assert (
            context_tokens.context_token_counter(messages)
            > count_tokens_approximately(messages) * 2
        )

    def test_the_counter_uses_the_latin_rate_on_code(self):
        """纯代码 / 英文按 3.8 估，**不再**套中文那把尺子。"""
        messages = [HumanMessage(content=_CODE)]

        assert context_tokens.effective_chars_per_token(messages) == pytest.approx(
            context_tokens.LATIN_CHARS_PER_TOKEN, abs=0.05
        )
        ours = context_tokens.context_token_counter(messages)
        upstream_default = count_tokens_approximately(messages)
        assert ours < upstream_default * 1.2, "代码不该再被高估 2.5 倍"

    def test_the_rate_follows_the_actual_mix(self):
        """中英各半时系数落在两档之间 —— 这就是「按比例折一个等效值」的意义。"""
        eff = context_tokens.effective_chars_per_token(
            [HumanMessage(content="甲" * 1000 + "a" * 1000)]
        )

        assert context_tokens.CJK_CHARS_PER_TOKEN < eff < context_tokens.LATIN_CHARS_PER_TOKEN

    def test_the_rate_falls_back_to_latin_when_there_is_no_text(self):
        """没文本可判（空消息 / 纯图片）时走非中文那一档：宁可估少，不要凭空按中文放大。"""
        assert context_tokens.effective_chars_per_token([]) == pytest.approx(
            context_tokens.LATIN_CHARS_PER_TOKEN
        )
