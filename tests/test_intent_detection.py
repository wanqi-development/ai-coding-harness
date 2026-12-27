"""One model call classifies the current request and validates plain JSON."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from ai_coding_harness.server.intent import (
    _INTENT_SPECS,
    SOURCE_CLARIFY,
    SOURCE_LLM,
    TASK_TYPES,
    _system_prompt,
    detect_intent,
)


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


@pytest.mark.parametrize(("example", "owner"), [
    ("退款功能现在怎么实现", "qa"),
    ("为什么 Agent 没领取步骤", "qa"),
    ("当前上下文为什么没有触发压缩", "qa"),
    ("解释 HTTP 500 的含义", "qa"),
    ("我想做一个退款功能", "plan"),
    ("退款还要支持部分退款", "plan"),
    ("需求已经明确了，新增退款接口，开始做吧，但还没有方案", "plan"),
    ("新发现重复退款，帮我修复", "plan"),
    ("排查并修复新发现的退款 Bug", "plan"),
    ("上轮只诊断出独立新 Bug，尚无修复方案，本轮说「修复吧」", "plan"),
    ("Plan 询问是否支持部分退款，本轮说「支持」", "plan"),
    ("上轮在澄清退款渠道选型，本轮说「选 A」", "plan"),
    ("原任务增加业务行为或改变验收标准，先修订方案", "plan"),
    ("退款接口返回 500，查原因，先别修改代码", "coding"),
    ("方案 #84 验收编译失败，只查原因", "coding"),
    ("已授权方案 #84，修复本次改动导致的编译回归，仍在原验收范围内", "coding"),
    ("确认实施方案 #84", "coding"),
    ("修复 PR #42 审查中的 P1 问题", "coding"),
    ("更新 README 中已经明确的启动命令", "coding"),
    ("把当前改动提交并推送", "coding"),
    ("关闭工作任务 #17，保留方案和工作区", "coding"),
    ("已推送的任务等待本机验收，用户反馈「windows现在是正常的，PR也已经合并了」", "coding"),
    ("上次核对 PR 合并状态并登记验收结果时失败，本轮说「重试」", "coding"),
    ("PR #3 合并了吗？", "qa"),
    ("上一轮只需解释验证方法，回答失败后用户说「重试」", "qa"),
    ("审查 PR #42，等我确认后再修", "review"),
    ("这个 Skill 为什么没有触发？", "skill-manager"),
])
def test_routing_examples_have_one_owner_in_the_classifier_prompt(example, owner):
    """验证提示词中的路由矩阵，真实模型识别质量需另外回放。"""
    owners = [spec.intent for spec in _INTENT_SPECS if example in spec.examples]
    assert owners == [owner]
    assert f"「{example}」" in _system_prompt()


def test_classifier_prompt_has_consistent_scope_and_authorization_boundaries():
    prompt = _system_prompt()
    for required in (
        "新功能没有已确认的可实施方案时",
        "独立新 Bug 首次要求修复或排查并修复时归 plan",
        "平台执行诊断归 qa",
        "目标项目接口 500、运行异常或构建失败的定位归 coding",
        "已授权任务目标与验收范围内的回归缺陷归 coding",
        "新增业务行为或改变验收标准时归 plan",
        "进入 coding 与获得修改授权分别判断",
        "不自动授权实施",
        "上一轮意图仅供参考，不机械沿用旧标签",
    ):
        assert required in prompt
    for obsolete in (
        "需求讨论、解释和排查",
        "要一个改动结果是 coding",
        "沿用上一轮的可执行意图",
        "判据只有一条",
        "修改平台加载实现或业务仓库源码归 coding",
    ):
        assert obsolete not in prompt


@pytest.mark.parametrize(("previous", "prior_reply", "message", "intent"), [
    pytest.param("plan", "退款需要支持部分退款吗？", "支持", "plan", id="clarify-support"),
    pytest.param("plan", "退款渠道 A 为原路退回，B 为余额退款，请选择", "选 A", "plan", id="clarify-choice"),
    pytest.param("coding", "已定位独立新 Bug，尚无修复方案", "修复吧", "plan", id="new-bug-fix"),
    pytest.param("qa", "退款功能尚无方案，需要先规划", "继续", "plan", id="ignore-old-qa-label"),
    pytest.param("plan", "方案 #84 已发布，是否确认实施？", "确认实施 #84", "coding", id="confirm-plan"),
    pytest.param("coding", "方案 #84 仍在原授权范围内，继续修复编译回归吗？", "继续", "coding", id="continue-regression"),
    pytest.param("coding", "方案 #84 和 PR #42 都有未完成工作，你指哪一个？", "继续", "coding", id="missing-business-target"),
    pytest.param("coding", "上轮未派 Coder，是否需要解释调度过程？", "只解释原因，不要继续执行", "qa", id="platform-follow-up"),
    pytest.param("qa", "你是要解释现有流程，还是处理别的事情？", "继续", "clarify", id="ambiguous-intent"),
])
async def test_short_reply_keeps_dialogue_and_uses_model_decision(
    previous, prior_reply, message, intent,
):
    """模拟模型返回，验证上下文和分流链路，不把模拟输出视为语义识别实测。"""
    model = AsyncMock()
    model.ainvoke.return_value = AIMessage(
        content=f'{{"intent":"{intent}","reason":"结合最近问题及授权判断"}}',
    )
    dialogue = [
        {"role": "user", "content": "先核对当前需求，不要提交其他改动"},
        {"role": "assistant", "content": prior_reply},
    ]
    decision = await detect_intent(
        message, model=model, previous_intent=previous, dialogue=dialogue,
    )
    system, context = model.ainvoke.await_args.args[0]
    assert system.content == _system_prompt()
    assert f"上一轮判定：{previous}" in context.content
    for item in dialogue:
        assert item["content"] in context.content
    assert context.content.endswith(f"本轮消息：{message}")
    assert decision.intent == ("qa" if intent == "clarify" else intent)
    assert decision.needs_clarification == (intent == "clarify")
    assert decision.source == (SOURCE_CLARIFY if intent == "clarify" else SOURCE_LLM)
    model.ainvoke.assert_awaited_once()
