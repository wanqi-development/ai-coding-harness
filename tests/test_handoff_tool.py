"""Direct model-selected handoff with one shared turn budget."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage
from langchain_core.runnables.config import var_child_runnable_config

from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM, QA_FORM, profile_for
from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.config import Settings
from ai_coding_harness.tools.handoff import (
    ALREADY,
    EMPTY_RESULT,
    NO_STATE,
    SAME_FORM,
    HandoffContext,
    build_handoff_tools,
    final_text,
)
from tests.turn_context import tool_config, turn_context
from tests.v3_events import (
    message_finish,
    message_start,
    reasoning,
    tool_finish,
    tool_start,
)
from tests.v3_events import (
    text as text_delta,
)


@dataclass
class _Inner:
    """内层那一轮：记下收到的 payload 与 config，回一段预设消息。"""

    messages: list[Any]
    error: BaseException | None = None

    def __post_init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.configs: list[dict[str, Any]] = []
        #: 跑内层那一刻的环境 config —— 断言「摘干净了」就靠它
        self.ambient: Any = "未记录"

    async def ainvoke(
        self, payload: dict[str, Any], config: dict[str, Any] | None = None, *, context=None,
    ) -> Any:
        self.context = context
        self.payloads.append(payload)
        self.configs.append(config or {})
        self.ambient = var_child_runnable_config.get()
        if self.error is not None:
            raise self.error
        return {"messages": self.messages}

    @property
    def inner_message(self) -> str:
        """内层收到的用户消息（``_inner_input`` 拼出来的那段）。"""
        return self.payloads[0]["messages"][0]["content"]


class _Manager:
    """假会话管理器：只记「按哪个 profile 取的智能体」，并给一个固定线程 id。"""

    def __init__(self, inner: _Inner) -> None:
        self._inner = inner
        self.profiles: list[Any] = []

    def get_agent(self, runtime: Any, session: Any, profile: Any) -> _Inner:
        self.runtime, self.session = runtime, session
        self.profiles.append(profile)
        return self._inner

    def thread_id(self, session: Any) -> str:
        return "thread-" + session.public_id.removeprefix("pub-")


@dataclass
class _StreamingInner:
    """内层那一轮的事件流版本：用来验证 handoff 的日志与用量并账。"""

    messages: list[Any]
    events: list[dict[str, Any]]

    def __post_init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.configs: list[dict[str, Any]] = []

    async def astream_events(
        self, payload: dict[str, Any], config: dict[str, Any] | None = None, version: str = "v3", *, context=None
    ):
        self.context = context
        self.payloads.append(payload)
        self.configs.append(config or {})

        async def gen():
            for event in self.events:
                yield event

        return gen()

    async def aget_state(self, config: dict[str, Any] | None = None, *, context=None) -> Any:
        return SimpleNamespace(values={"messages": self.messages})


@pytest.fixture
def ambient():
    """注入外层 configurable —— 真实路径里由 server 层经 ``RunnableConfig`` 带下来。"""

    def _set(request: TurnRequest | None = None, **extra: Any) -> TurnContext | None:
        context = turn_context(request, session=SimpleNamespace(public_id="pub-1")) if request is not None else None
        config = tool_config(context) if context else {"configurable": {}}
        config["configurable"].update(extra)
        var_child_runnable_config.set(config)
        return context

    token = var_child_runnable_config.set({"configurable": {}})
    yield _set
    var_child_runnable_config.reset(token)


def _context(
    inner: _Inner, *, form: str = QA_FORM, settings: Settings | None = None
) -> HandoffContext:
    return HandoffContext(
        manager=_Manager(inner),
        settings=settings or Settings(),
        form=form,
    )


async def _call(
    tool: Any,
    *,
    target_intent: str = "coding",
    reason: str = "手上没有建 PR 的工具",
    notes: str = "",
    runtime: ToolRuntime | None = None,
) -> str:
    payload: dict[str, Any] = {"target_intent": target_intent, "reason": reason, "notes": notes}
    if runtime is not None:
        payload["runtime"] = runtime
    return await tool.ainvoke(payload)


def _runtime(events: list[dict[str, Any]]) -> ToolRuntime:
    return ToolRuntime(
        state={},
        context=None,
        config={"run_id": UUID("00000000-0000-0000-0000-000000000001")},
        stream_writer=events.append,
        tool_call_id="handoff-call",
        store=None,
    )


@pytest.mark.parametrize("streaming", [False, True])
async def test_handoff_passes_native_context(ambient, streaming):
    state = TurnRequest(message="继续")
    ambient(state)
    messages = [AIMessage("完成")]
    inner = _StreamingInner(messages, []) if streaming else _Inner(messages)
    ctx = _context(inner)
    runtime = _runtime([])
    runtime.context = turn_context(state, session=SimpleNamespace(public_id="pub-2"))
    await _call(build_handoff_tools(ctx)[0], runtime=runtime)
    assert inner.context is runtime.context
    assert ctx.manager.runtime is runtime.context.runtime
    assert ctx.manager.session is runtime.context.session
    assert inner.configs[0]["configurable"]["thread_id"] == "thread-2::handoff-1"
    assert inner.context.request is state
    assert "turn_state" not in inner.configs[0]["configurable"]


class TestRefusals:
    """不交接的那些情形：每条理由都是给模型的指令，不是错误。"""

    async def test_no_round_context_refuses(self, ambient):
        """没有 ``TurnContext``（脚本直调工具）时不能瞎跑：交给用户的话由外层说。"""
        ambient()
        inner = _Inner([AIMessage("不该跑到这里")])
        out = await _call(build_handoff_tools(_context(inner))[0])
        assert out == NO_STATE
        assert inner.payloads == []

    async def test_qa_can_handoff_when_it_resolves_clarification_from_dialogue(self, ambient):
        state = TurnRequest(message="继续",
            dialogue=[{"role": "assistant", "content": "要实施方案 #79 吗？"}],
        )
        context = ambient(state, clarification={"reason": "分类器未能分流"})
        inner = _Inner([AIMessage("已核对范围")])
        ctx = _context(inner, form=QA_FORM)
        result = await _call(build_handoff_tools(ctx)[0], target_intent="coding")
        assert "已交给「coding」" in result
        assert "实施方案 #79" in str(inner.payloads[0])
        assert context.handoff.count == 1

    async def test_second_attempt_in_the_same_round_refuses(self, ambient):
        """额度扣在尝试上：同一轮第二次交接直接拒 —— 被拒之后还再试的多半是原地甩锅。"""
        state = TurnRequest(message="做点事")
        ambient(state)
        inner = _Inner([AIMessage("来过了")])
        tool = build_handoff_tools(_context(inner))[0]

        await _call(tool)
        assert len(inner.payloads) == 1

        assert await _call(tool) == ALREADY
        assert len(inner.payloads) == 1, "第二次不该再跑一趟内层"

    async def test_selecting_the_same_form_refuses(self, ambient):
        """重判还落在本形态上：这件事本来就该你做，接着做。"""
        state = TurnRequest(message="做点事")
        ambient(state)
        inner = _Inner([AIMessage("不该跑到这里")])
        out = await _call(build_handoff_tools(_context(inner, form=QA_FORM))[0], target_intent="qa")
        assert out == SAME_FORM
        assert inner.payloads == []

    async def test_refusals_do_not_look_like_errors(self, ambient):
        """都是普通字符串：说成「失败 / 错误」会让模型当成环境故障去重试。"""
        ambient()
        tool = build_handoff_tools(_context(_Inner([])))[0]
        out = await _call(tool)
        assert isinstance(out, str)
        assert "失败" not in out and "错误" not in out


class TestDispatch:
    """放行之后：按重判结果取形态、跑在派生线程上、把正文带回来。"""

    async def test_it_assembles_the_target_form(self, ambient):
        manager_inner = _Inner([AIMessage("方案已经改完了")])
        ctx = _context(manager_inner)
        state = TurnRequest(message="别给方案了，直接改")
        ambient(state)

        out = await _call(build_handoff_tools(ctx)[0])

        assert [p.form for p in ctx.manager.profiles] == ["orchestrate"]
        assert "已交给「coding」形态完成" in out
        assert "方案已经改完了" in out

    async def test_it_logs_the_inner_run_and_merges_usage(self, ambient, caplog):
        """内层不再「隐形」：普通调用不在事件消费层重复打印，用量仍并回外层账。"""
        inner = _StreamingInner(
            [AIMessage("改完了")],
            [
                message_start(),
                message_finish(usage={"input_tokens": 120, "output_tokens": 8}),
                tool_start("read_file", call_id="c1", input={"file_path": "/a.py"}),
                tool_finish(call_id="c1", output="class A: pass"),
            ],
        )
        state = TurnRequest(message="直接改")
        merged: list[dict[str, Any]] = []
        context = ambient(state)
        context.handoff.usage_sink = merged.append

        with caplog.at_level(logging.INFO):
            out = await _call(build_handoff_tools(_context(inner))[0])

        assert "已交给「coding」形态完成" in out
        lines = [record.getMessage() for record in caplog.records]
        assert not any("LLM 调用完成" in line for line in lines), lines
        # Tool logging is emitted by LoggingMiddleware; this event consumer only logs LLMs.
        assert not any("handoff [run=c1" in line and "read_file" in line for line in lines), lines
        assert merged and merged[0]["totals"]["input"] == 120

    async def test_inner_events_form_a_run_tree_for_the_ui(self, ambient):
        """内层正文 / 思考 / 工具通过 stream_writer 回传，run_id 保持父子关系。"""
        inner = _StreamingInner(
            [AIMessage("改完了")],
            [
                message_start(agent="coder"),
                text_delta("内层正文", agent="coder"),
                reasoning("内层思考", agent="coder"),
                message_finish(agent="coder"),
                tool_start("read_file", call_id="c1", input={"file_path": "/a.py"}),
                tool_finish(call_id="c1", output="class A: pass"),
            ],
        )
        traces: list[dict[str, Any]] = []
        state = TurnRequest(message="直接改")
        ambient(state)

        await _call(build_handoff_tools(_context(inner))[0], runtime=_runtime(traces))

        assert traces[0]["node_kind"] == "handoff"
        assert traces[0]["phase"] == "start"
        assert traces[0]["run_id"] == "handoff:handoff-call"
        assert traces[0]["parent_run_id"] == "00000000-0000-0000-0000-000000000001"
        assert any(
            trace["node_kind"] == "model"
            and trace["phase"] == "delta"
            and trace["content"] == "内层正文"
            and trace["parent_run_id"] == "handoff:handoff-call"
            for trace in traces
        )
        assert any(
            trace["node_kind"] == "model"
            and (trace.get("data") or {}).get("part") == "reasoning"
            and trace["content"] == "内层思考"
            for trace in traces
        )
        assert any(
            trace["node_kind"] == "tool"
            and trace["name"] == "read_file"
            and trace["run_id"] == "c1"
            for trace in traces
        )

    async def test_inner_run_gets_a_derived_thread(self, ambient):
        """内层不能蹭外层线程：``checkpoint_ns`` 会被重置成 ``""``，两边落到同一个根槽。"""
        inner = _Inner([AIMessage("做完了")])
        state = TurnRequest(message="直接改")
        ambient(state)

        await _call(build_handoff_tools(_context(inner))[0])

        assert inner.configs[0]["configurable"]["thread_id"] == "thread-1::handoff-1"

    async def test_inner_run_carries_terms_and_the_same_state(self, ambient):
        """词表要带下去（脱敏）、``TurnRequest`` 与外层同一个；不注入意图文案。"""
        inner = _Inner([AIMessage("做完了")])
        state = TurnRequest(message="直接改")
        ambient(state, redact_terms=("synth-token",))

        await _call(build_handoff_tools(_context(inner))[0])

        configurable = inner.configs[0]["configurable"]
        assert "intent" not in configurable
        assert configurable["redact_terms"] == ("synth-token",)
        assert inner.context.request is state

    async def test_inner_run_gets_its_own_recursion_limit(self, ambient):
        settings = Settings(agent_recursion_limit=77)
        inner = _Inner([AIMessage("做完了")])
        state = TurnRequest(message="直接改")
        ambient(state)

        await _call(build_handoff_tools(_context(inner, settings=settings))[0])

        assert inner.configs[0]["recursion_limit"] == 77

    async def test_the_inner_round_is_detached_from_the_outer_stream(self, ambient):
        """跑内层时把环境 config 摘干净。

        不摘的话内层模型的正文会带着**空 namespace** 混进外层 v3 流，被 ``V3Translator``
        当成外层自己的回答下发并落库 —— 正是要避免的那类「一轮里冒出别人的话」。
        """
        inner = _Inner([AIMessage("做完了")])
        state = TurnRequest(message="直接改")
        ambient(state)

        await _call(build_handoff_tools(_context(inner))[0])

        assert inner.ambient == {}, "内层不该看到外层的事件流上下文"
        # 摘掉之后必须还原：后面还有别的工具要在这个 config 下跑
        assert var_child_runnable_config.get()["configurable"]["__pregel_runtime"].context.request is state

    async def test_the_original_wording_is_forwarded(self, ambient):
        """交给对方的是**原话**，不是模型转述 —— 工具上没有「转述」参数就是为了这个。"""
        inner = _Inner([AIMessage("做完了")])
        state = TurnRequest(
            message="把 src/a.py 里的 create_user 改成不用 ORM",
            dialogue=[
                {"role": "user", "content": "先看看这个仓库"},
                {"role": "assistant", "content": "再给我出个方案"},
            ],
        )
        ambient(state)

        await _call(
            build_handoff_tools(_context(inner))[0],
            reason="手上没有写权限",
            notes="方案已经批准，直接改",
        )

        text = inner.inner_message
        assert "把 src/a.py 里的 create_user 改成不用 ORM" in text
        assert "先看看这个仓库" in text and "再给我出个方案" in text
        assert "手上没有写权限" in text
        assert "方案已经批准，直接改" in text

    async def test_notes_are_optional(self, ambient):
        inner = _Inner([AIMessage("做完了")])
        ambient(TurnRequest(message="直接改"))
        await _call(build_handoff_tools(_context(inner))[0])
        assert "交接补充" not in inner.inner_message


class TestResultShape:
    async def test_empty_result_is_not_padded_by_the_outer_model(self, ambient):
        """内层没正文：明确说「没拿到结果」，别让外层模型替它编。"""
        inner = _Inner([AIMessage("")])
        ambient(TurnRequest(message="直接改"))
        out = await _call(build_handoff_tools(_context(inner))[0])
        assert out == EMPTY_RESULT

    async def test_long_result_is_truncated(self, ambient):
        settings = Settings(handoff_result_max=20)
        inner = _Inner([AIMessage("甲" * 200)])
        ambient(TurnRequest(message="直接改"))

        out = await _call(build_handoff_tools(_context(inner, settings=settings))[0])

        assert "（结果过长，已截断）" in out
        assert "甲" * 21 not in out
        assert "甲" * 20 in out

    async def test_result_within_the_limit_is_untouched(self, ambient):
        body = "乙" * 20
        inner = _Inner([AIMessage(body)])
        ambient(TurnRequest(message="直接改"))
        out = await _call(build_handoff_tools(_context(inner))[0])
        assert "已截断" not in out and body in out


class TestFinalText:
    """取内层正文：最后一条**有正文**的 AI 消息（工具往返也在消息里）。"""

    def test_empty_messages_yield_nothing(self):
        assert final_text({"messages": []}) == ""
        assert final_text({}) == ""

    def test_non_mapping_result_yields_nothing(self):
        assert final_text("随便什么") == ""

    def test_the_last_ai_message_wins(self):
        result = {"messages": [AIMessage("先查一下"), AIMessage("结论在这里")]}
        assert final_text(result) == "结论在这里"

    def test_trailing_blank_ai_message_is_skipped(self):
        """收尾那条常常是空的（工具调用后的占位）—— 不算结论。"""
        result = {"messages": [AIMessage("结论在这里"), AIMessage("   ")]}
        assert final_text(result) == "结论在这里"

    def test_content_blocks_are_recognized(self):
        """v3 的正文可能是内容块列表，不是裸字符串。"""
        result = {"messages": [AIMessage([{"type": "text", "text": "块里的结论"}])]}
        assert final_text(result) == "块里的结论"

    def test_only_ai_messages_count(self):
        class _NotAi:
            content = "别的角色的消息"

        assert final_text({"messages": [_NotAi()]}) == ""


async def test_handoff_retains_other_paused_workspace_across_rebuild(ambient, monkeypatch):
    import json

    from langgraph.errors import GraphInterrupt
    from langgraph.types import Interrupt

    from ai_coding_harness.agent.handoff_state import HandoffState
    from ai_coding_harness.session.task_context import TaskContext

    pauses = [Interrupt({"approval_id": key}, id=key) for key in ("a", "b")]

    class Stream:
        async def __aiter__(self):
            for event in []:
                yield event

        async def interrupts(self):
            return pauses

    class Inner(_StreamingInner):
        async def astream_events(self, *args, **kwargs):
            return Stream()

    def pause(payload):
        if payload["approval_id"] == "a" and len(pauses) == 1:
            return "allow"
        raise GraphInterrupt((pauses[0],))

    monkeypatch.setattr("ai_coding_harness.tools.handoff.interrupt", pause)
    tool = build_handoff_tools(_context(Inner([], [])))[0]
    context = ambient(TurnRequest(message="code"))
    context.approval_tasks = {
        key: TaskContext(1, index, f"/repo/{index}", task_id=3, operation="execute")
        for index, key in enumerate(("a", "b"), 1)
    }
    with pytest.raises(GraphInterrupt):
        await _call(tool, runtime=_runtime([]))
    saved = json.loads(json.dumps(context.handoff.checkpoint()))
    pauses.pop(0)
    rebuilt = ambient(TurnRequest(message="code"))
    rebuilt.handoff = HandoffState.restore(saved)
    with pytest.raises(GraphInterrupt):
        await _call(tool, runtime=_runtime([]))
    assert rebuilt.approval_checkpoint("b")["session_repo_id"] == 2
    assert rebuilt.approval_checkpoint("a") is None


async def test_resume_nested_approval_replays_previous_answers_on_original_thread(ambient, monkeypatch):
    context = ambient(TurnRequest(message="继续"))
    context.handoff.count = 1
    context.handoff.approval = {
        "tool_call_id": "handoff-call", "ordinal": 1, "intent": "coding",
        "payload": {"approval_id": "second"}, "interrupt_id": "interrupt-2",
        "previous": [{"approval_id": "first"}],
    }
    replayed = []

    def answer(payload):
        replayed.append(payload["approval_id"])
        return "answer-" + payload["approval_id"]

    monkeypatch.setattr("ai_coding_harness.tools.handoff.interrupt", answer)
    inner = _StreamingInner([AIMessage("已完成")], [])
    tool = build_handoff_tools(_context(inner, settings=Settings(max_handoffs=1)))[0]
    await _call(tool, runtime=_runtime([]))
    assert replayed == ["first", "second"]
    assert inner.configs[0]["configurable"]["thread_id"] == "thread-1::handoff-1"
    assert inner.payloads[0].resume == {"interrupt-2": "answer-second"}
    assert context.handoff.approval is None
    assert context.handoff.count == 1
    assert await _call(tool) == ALREADY


async def test_configured_handoff_limit_allocates_separate_threads(ambient):
    ambient(TurnRequest(message="继续"))
    inner = _Inner([AIMessage("已完成")])
    tool = build_handoff_tools(_context(inner, settings=Settings(max_handoffs=2)))[0]
    await _call(tool)
    await _call(tool)
    assert await _call(tool) == ALREADY
    assert [config["configurable"]["thread_id"] for config in inner.configs] == [
        "thread-1::handoff-1", "thread-1::handoff-2",
    ]


async def test_handoff_excludes_skill_manager(ambient):
    from pydantic import ValidationError

    ctx = _context(_Inner([AIMessage("已完成")]))
    with pytest.raises(ValidationError):
        await _call(build_handoff_tools(ctx)[0], target_intent="skill-manager")


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(("source", "target", "message", "notes"), [
    pytest.param(
        QA_FORM, "plan", "想做退款功能，支持哪些渠道还没确定",
        "目标为新增退款。尚无方案和实施授权。待确认渠道。", id="qa-new-requirement",
    ),
    pytest.param(
        QA_FORM, "coding", "退款接口返回 500，查原因，先别改",
        "证据为退款接口 500。仓库 repo-1，只授权诊断，禁止修改和提交。", id="qa-project-diagnosis",
    ),
    pytest.param(
        ORCHESTRATE_FORM, "plan", "修复吧",
        "已定位独立新 Bug，尚无方案。复现为重复退款，先规划，不提交。", id="coding-new-bug",
    ),
    pytest.param(
        ORCHESTRATE_FORM, "plan", "原方案 #84 增加部分退款验收",
        "目标为方案 #84，任务 #16，分支 feature/refund，新增验收尚待确认。", id="coding-new-acceptance",
    ),
    pytest.param(
        ORCHESTRATE_FORM, "qa", "为什么 Agent 没领取步骤，只解释原因",
        "查询方案 #84 的平台执行记录，不重试、不修改步骤。", id="coding-platform-diagnosis",
    ),
])
async def test_role_handoff_preserves_context_and_does_not_grant_task_binding(
    ambient, streaming, source, target, message, notes,
):
    request = TurnRequest(
        message=message,
        dialogue=[{"role": "assistant", "content": "只处理当前目标，其他操作等待确认"}],
    )
    context = ambient(request)
    inner = _StreamingInner([AIMessage("已核对当前目标")], []) if streaming else _Inner(
        [AIMessage("已核对当前目标")],
    )
    ctx = _context(inner, form=source)
    assert context.task is None

    await _call(
        build_handoff_tools(ctx)[0], target_intent=target,
        reason="本轮目标属于目标形态职责", notes=notes,
    )

    assert ctx.manager.profiles == [profile_for(target)]
    assert len(inner.payloads) == 1
    text = inner.payloads[0]["messages"][0]["content"]
    for required in (message, notes, request.dialogue[0]["content"]):
        assert required in text
    for required in (
        "任务状态和权限以真实绑定及工具回执为准",
        "交接不新增实施或交付授权",
        "不派发仓库修改",
        "独立新 Bug 修复须先规划",
        "完成后收尾",
    ):
        assert required in text
    assert context.task is None and inner.context.task is None
    assert inner.context.request is request
    assert context.handoff.count == 1

async def test_handoff_restores_confirmed_todo_tree_and_rebuilds_runtime_aliases(ambient, monkeypatch):
    from ai_coding_harness.core.stream import V3Translator
    from ai_coding_harness.server.output_run_context import current_logical_run
    from tests.test_todo_binding_stream import bind, child, feed

    context = ambient(TurnRequest(message="继续"))
    token = current_logical_run.set("run-1")
    try:
        trace = V3Translator(run_id="run-1")
        feed(trace, bind(), child(text="先前委派"))
        context.handoff.count = 1
        context.handoff.approval = {
            "tool_call_id": "handoff-call", "ordinal": 1, "intent": "coding",
            "payload": {"approval_id": "first"}, "interrupt_id": "interrupt-1",
            "todo_state": trace.checkpoint(),
        }
        monkeypatch.setattr("ai_coding_harness.tools.handoff.interrupt", lambda payload: "approved")
        inner = _StreamingInner([AIMessage("已完成")], [
            bind("call-b", "resumed-runtime"), child("resumed-runtime", "后续委派", "completed"),
        ])
        events = []
        await _call(build_handoff_tools(_context(inner))[0], runtime=_runtime(events))
        trees = [item["data"]["items"] for item in events if item["node_kind"] == "todos"]
        kids = trees[-1][1]["children"]
        assert [item["content"] for item in kids] == ["先前委派", "后续委派"]
        assert len({item["id"] for item in kids}) == 2
    finally:
        current_logical_run.reset(token)
