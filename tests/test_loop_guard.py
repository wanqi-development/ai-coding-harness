"""空转刹车：同一工具同一参数反复调用时，先劝、再停。

缘起是 2026-09-21 那轮 686 秒 —— 日志里 ``execute git status`` 与 ``git log`` 交错着
来回转，每一圈都是「同样的输入、同样的输出」，模型却当成进展。所以这一层必须钉住两件事：

1. **数的是本轮出现次数，不要求相邻**。只数「连续重复」会把那次事故整个漏掉。
2. **第 N 次不执行、只回一条带理由的 ToolMessage；第 N+1 次才抛 ``TurnStop``**。前者
   让模型有机会换做法，后者才是刹车 —— 一上来就抛，模型连改的机会都没有。

阈值与开关由中间件配置（``repeats <= 0`` 整层直通），没有轮次上下文时同样直通 ——
单测、脚本直接跑图不该被这层影响。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import tool
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.handoff_state import HandoffState
from ai_coding_harness.agent.middleware import (
    ABORT_REASON,
    LOOP_ABORT_MARKER,
    LoopGuardMiddleware,
    TurnState,
    TurnStop,
    guard,
)
from ai_coding_harness.agent.middleware.assembly import MiddlewareContext
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.config import Settings
from tests.agent_middleware import graph_middleware
from tests.test_turn_context_middleware import _Recorder
from tests.turn_context import tool_config, turn_context


@pytest.fixture
def use_state():
    def _use(context):
        var_child_runnable_config.set(tool_config(context) if context else {"configurable": {}})

    token = var_child_runnable_config.set({"configurable": {}})
    yield _use
    var_child_runnable_config.reset(token)


def _request(name: str, args: Any, call_id: str = "call-1") -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": name, "args": args, "id": call_id},
        tool=None,
        state=None,
        runtime=None,
    )


class _Handler:
    """假工具：记下「真跑到了」几次。

    守关键不变量 —— 被判重复的那次**不能**进工具，否则工作照做、只是嘴上劝一句，
    刹车就白装了。
    """

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, request: ToolCallRequest) -> ToolMessage:
        self.calls += 1
        name = str(request.tool_call.get("name") or "")
        return ToolMessage(content="真跑了", name=name, tool_call_id="call-1")


async def test_maven_edits_get_another_attempt_and_preserve_the_last_real_result(
    use_state, monkeypatch,
):
    from ai_coding_harness.session.task_context import TaskContext

    use_state(turn_context(task=TaskContext(1, 1, "/ai_coding/project/repo")))
    probe = AsyncMock(side_effect=["before", "before", "after", "after", "", ""])
    monkeypatch.setattr(guard, "validation_input_version", probe)
    handler = AsyncMock(return_value=ToolMessage(
        name="execute", tool_call_id="test", content=(
            "[ERROR] Tests run: 52, Failures: 1\n[Command failed with exit code 1]"
        ),
    ))
    middleware = LoopGuardMiddleware(agent="coder", repeats=3)
    command = "mvn -f /ai_coding/project/repo/pom.xml -pl :service -am -Dtest=ServiceTest test"
    for number in range(4):
        result = await middleware.awrap_tool_call(
            _request("execute", {"command": command}, f"run-{number}"), handler,
        )
        assert result.status == "success"

    request = _request("execute", {"command": command}, "blocked")
    warning = await middleware.awrap_tool_call(request, handler)
    assert warning.status == "error"
    with pytest.raises(TurnStop) as error:
        await middleware.awrap_tool_call(request, handler)
    assert handler.await_count == 4
    assert "退出码 1" in error.value.marker
    assert "Tests run: 52, Failures: 1" in error.value.extra["last_validation"]


class _ToolScript(_Recorder):
    script: list[dict[str, Any]]

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        step = len(self.seen)
        self.seen.append(list(messages))
        calls = [dict(self.script[step], id=f"call-{step}")] if step < len(self.script) else []
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])


async def test_budget_counts_rejected_main_requests_and_stops_inside_subagent():
    executed = []

    @tool
    async def record_probe() -> str:
        """Record that the child tool was executed."""
        executed.append(True)
        return "completed"

    state = TurnState()
    context = turn_context(state)
    limits = MiddlewareContext(settings=Settings(_env_file=None, turn_tool_call_limit=3, turn_tool_call_warning=2))
    context.guard.last_validation = "mvn test（退出码 0）"
    delegation = {
        "name": "task", "args": {"subagent_type": "reviewer", "description": "Run the probe"},
    }
    model = _ToolScript(script=[
        delegation,  # Rejected before execution, since there is no todo yet.
        {"name": "write_todos", "args": {"todos": [{"content": "Review", "status": "in_progress"}]}},
        delegation,
    ])
    reviewer = _ToolScript(script=[{"name": "record_probe", "args": {}}])
    agent = build_agent(
        model=model, backend=None, tools=[], store=None, checkpointer=None,
        system_prompt="Coding", middleware=graph_middleware("main", model, context=limits),
        subagents=build_subagents(
            tools_by_role={"reviewer": [record_probe]}, model_for=lambda _: reviewer,
            middleware_for=lambda role, model: graph_middleware(role, model, context=limits),
        ),
    )
    with pytest.raises(TurnStop) as error:
        await agent.ainvoke(
            {"messages": [{"role": "user", "content": "审查代码"}]},
            config={"configurable": {"turn_state": state}}, context=context,
        )

    assert "合计已请求 2 次" in model.seen[2][0].text
    assert "合计已请求 3 次" in reviewer.seen[0][0].text
    assert not executed
    assert error.value.extra == {
        "aborted": "tool_budget", "tool": "record_probe", "tool_attempts": 4, "tool_limit": 3,
        "last_validation": context.guard.last_validation,
    }


async def test_agent_limit_applies_per_delegation_and_main_keeps_its_own_budget():
    executed = []

    @tool
    async def probe(label: str) -> str:
        """Record which calls reached the tool."""
        executed.append(label)
        return label

    reviewer = _ToolScript(script=[
        {"name": "probe", "args": {"label": label}}
        for label in ["first", "blocked-first", "second", "blocked-second"]
    ])
    main_calls = []
    for description in ["First review", "Second review"]:
        main_calls.extend([
            {"name": "write_todos", "args": {"todos": [
                {"content": description, "status": "in_progress"},
            ]}},
            {"name": "task", "args": {"subagent_type": "reviewer", "description": description}},
        ])
    main_calls.append({"name": "probe", "args": {"label": "blocked-main"}})
    state = TurnState()
    context = turn_context(state)
    main_model = _ToolScript(script=main_calls)
    main_context = MiddlewareContext(settings=Settings(_env_file=None, turn_tool_call_limit=10, agent_tool_call_limit=4))
    reviewer_context = MiddlewareContext(
        settings=Settings(_env_file=None, turn_tool_call_limit=10, agent_tool_call_limit=1)
    )
    agent = build_agent(
        model=main_model, backend=None, tools=[probe], store=None,
        checkpointer=None, system_prompt="Coding",
        middleware=graph_middleware("main", main_model, context=main_context),
        subagents=build_subagents(
            tools_by_role={"reviewer": [probe]}, model_for=lambda _: reviewer,
            middleware_for=lambda role, model: graph_middleware(
                role, model, context=reviewer_context,
            ),
        ),
    )
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": "Review twice"}]},
        config={"configurable": {"turn_state": state}, "recursion_limit": 100}, context=context,
    )
    assert executed == ["first", "second"]
    assert "run limit exceeded" in result["messages"][-1].text
    assert context.guard.tool_attempts == 6
    assert context.guard.aborted is None


def _round(repeats):
    return turn_context(), LoopGuardMiddleware(repeats=repeats)


async def _call(state, use_state, name: str, args: Any, *, call_id: str = "call-1"):
    context, middleware = state
    use_state(context)
    return await middleware.awrap_tool_call(_request(name, args, call_id), _Handler())


async def _guarded(state, use_state, name: str, args: Any):
    context, middleware = state if state else (None, LoopGuardMiddleware())
    use_state(context)
    handler = _Handler()
    out = await middleware.awrap_tool_call(_request(name, args), handler)
    return out, handler


class TestNoteCall:
    """计数本身：键是「工具名 + 参数」，参数顺序不该影响结果。"""

    def test_same_name_and_args_count_up(self):
        state = GuardState()
        assert state.note_call("execute", {"command": "git status"}) == 1
        assert state.note_call("execute", {"command": "git status"}) == 2

    def test_different_args_are_different_buckets(self):
        state = GuardState()
        state.note_call("execute", {"command": "git status"})
        assert state.note_call("execute", {"command": "git log"}) == 1

    def test_different_tool_is_a_different_bucket(self):
        state = GuardState()
        state.note_call("read_file", {"file_path": "/a"})
        assert state.note_call("write_file", {"file_path": "/a"}) == 1

    def test_argument_order_does_not_matter(self):
        """``json.dumps(sort_keys=True)`` 的意义：``{a,b}`` 与 ``{b,a}`` 是同一次调用。

        参数顺序由模型生成、每次都可能不同，按顺序比较等于每次都算新调用 —— 那这层就
        永远数不到 3。
        """
        state = GuardState()
        state.note_call("edit_file", {"file_path": "/a", "old": "x"})
        assert state.note_call("edit_file", {"old": "x", "file_path": "/a"}) == 2

    def test_missing_args_do_not_crash(self):
        """``args`` 缺失时是 ``None``，不是 dict —— 得有个桶装着它。"""
        state = GuardState()
        assert state.note_call("execute", None) == 1
        assert state.note_call("execute", None) == 2

    def test_unserializable_args_fall_back_to_repr(self):
        """参数里塞了不可序列化的东西（模型偶尔这么干）时不能炸在计数上。"""
        state = GuardState()
        assert state.note_call("execute", {"blob": object()}) == 1


class TestHandoffState:
    def test_handoff_quota_is_consumed_one_at_a_time(self):
        """交接额度：默认一次，用完返回 ``None``（内层那轮还要拿序号拼线程 id）。"""
        state = HandoffState()
        assert state.reserve(1) == 1
        assert state.reserve(1) is None

    def test_handoff_quota_follows_the_setting(self):
        state = HandoffState()
        assert state.reserve(2) == 1
        assert state.reserve(2) == 2
        assert state.reserve(2) is None


class TestStraightThrough:
    """该直通的一律直通 —— 这层是刹车，不是路障。"""

    async def test_without_turn_state_nothing_is_counted(self, use_state):
        """单测、脚本直接跑图时没有 configurable —— 那时必须完全不受影响。"""
        for _ in range(5):
            out, handler = await _guarded(None, use_state, "execute", {"command": "git status"})
            assert isinstance(out, ToolMessage) and out.status != "error"
            assert handler.calls == 1

    async def test_threshold_zero_turns_the_guard_off(self, use_state):
        """``LOOP_GUARD_REPEATS=0`` 是关掉这一层的开关：配上就得真关。"""
        state = _round(repeats=0)
        for _ in range(5):
            out, handler = await _guarded(state, use_state, "execute", {"command": "ls"})
            assert isinstance(out, ToolMessage) and out.status != "error"
            assert handler.calls == 1

    async def test_below_the_threshold_the_tool_really_runs(self, use_state):
        state = _round(repeats=3)
        assert (await _guarded(state, use_state, "execute", {"command": "ls"}))[1].calls == 1
        assert (await _guarded(state, use_state, "execute", {"command": "ls"}))[1].calls == 1


class TestWarnThenStop:
    async def test_nth_call_is_refused_with_a_reason(self, use_state):
        """第 N 次：不执行，回一条 ``status="error"`` 的 ``ToolMessage``。"""
        state = _round(repeats=3)
        name, args = "execute", {"command": "git status"}
        await _call(state, use_state, name, args)
        await _call(state, use_state, name, args)

        out, handler = await _guarded(state, use_state, name, args)
        assert handler.calls == 0, "判了重复还让工具跑，等于只是嘴上劝一句"
        assert isinstance(out, ToolMessage)
        assert out.status == "error"
        assert out.tool_call_id == "call-1", "配不上 id 就还是个孤儿"
        assert out.name == "execute"
        assert "3 次" in out.content and "execute" in out.content

    async def test_next_call_stops_the_turn(self, use_state):
        """第 N+1 次：抛 ``TurnStop``，本轮到此为止。"""
        state = _round(repeats=3)
        name, args = "execute", {"command": "git status"}
        for _ in range(3):
            await _call(state, use_state, name, args)

        with pytest.raises(TurnStop) as caught:
            await _call(state, use_state, name, args)
        stop = caught.value
        assert stop.marker == LOOP_ABORT_MARKER
        assert stop.extra["aborted"] == ABORT_REASON
        assert stop.extra["tool"] == "execute"
        assert stop.extra["repeats"] == 4

    async def test_the_stop_is_also_left_on_the_state(self, use_state):
        """抛出之外还要落在 ``state.aborted`` 上。

        万一异常被某层吃成了 ``ToolMessage``，service 收尾时还得靠这个标记发现「本轮
        其实被刹了」—— 少了它，那一轮会以「智能体完成」记进库。
        """
        state = _round(repeats=1)
        await _call(state, use_state, "execute", {"command": "ls"})

        with pytest.raises(TurnStop) as caught:
            await _call(state, use_state, "execute", {"command": "ls"})
        assert state[0].guard.aborted is caught.value

    async def test_it_returns_a_tool_message_not_a_command(self, use_state):
        """返回 ``Command`` 会改变图怎么走 —— 这里只是想给模型捎句话。"""
        out = await _call(_round(repeats=1), use_state, "execute", {"command": "ls"})
        assert isinstance(out, ToolMessage) and not isinstance(out, Command)

    async def test_a_call_without_an_id_still_returns(self, use_state):
        """``tool_call_id`` 是必填 ``str``，写成 ``None`` 会当场校验失败。"""
        use_state(turn_context())
        await LoopGuardMiddleware(repeats=2).awrap_tool_call(
            _request("execute", {"command": "ls"}), _Handler()
        )
        request = ToolCallRequest(
            tool_call={"name": "execute", "args": {"command": "ls"}, "id": None},
            tool=None,
            state=None,
            runtime=None,
        )
        out = await LoopGuardMiddleware(repeats=2).awrap_tool_call(request, _Handler())
        assert isinstance(out, ToolMessage) and out.tool_call_id == ""


class TestInterleavedRepeats:
    """数的是本轮出现次数，不要求相邻 —— 这正是那次事故的形状。"""

    async def test_a_sibling_call_in_between_does_not_reset_the_count(self, use_state):
        """``git status`` / ``git log`` 交错时，第三个 ``git status`` 照样得被拦。"""
        state = _round(repeats=3)
        await _call(state, use_state, "execute", {"command": "git status"})
        await _call(state, use_state, "execute", {"command": "git log"})
        await _call(state, use_state, "execute", {"command": "git status"})
        await _call(state, use_state, "execute", {"command": "git log"})

        out, handler = await _guarded(
            state, use_state, "execute", {"command": "git status"}
        )
        assert handler.calls == 0
        assert isinstance(out, ToolMessage) and out.status == "error"

    async def test_a_different_argument_is_still_allowed(self, use_state):
        """换个参数就是新信息：不能连着一并拦掉，否则模型连换做法都做不到。"""
        state = _round(repeats=2)
        await _call(state, use_state, "execute", {"command": "git status"})
        await _call(state, use_state, "execute", {"command": "git status"})

        _out, handler = await _guarded(
            state, use_state, "execute", {"command": "git status --short"}
        )
        assert handler.calls == 1

    async def test_the_other_tool_keeps_its_own_budget(self, use_state):
        state = _round(repeats=2)
        for _ in range(2):
            await _call(state, use_state, "execute", {"command": "ls"})

        _out, handler = await _guarded(state, use_state, "read_file", {"file_path": "/a"})
        assert handler.calls == 1


class TestWarningShapeReachesTheModel:
    async def test_warning_names_the_tool_and_the_count(self, use_state):
        """理由要能照着改：说清楚是哪个工具、第几次、为什么不再执行。"""
        state = _round(repeats=2)
        await _call(state, use_state, "write_todos", {"todos": []})

        out = await _call(state, use_state, "write_todos", {"todos": []})
        assert isinstance(out, ToolMessage)
        assert "write_todos" in out.content
        assert "2 次" in out.content
        assert "换个做法" in out.content


async def test_repeated_pause_replays_without_spending_budget_or_incrementing_repeat_count(use_state):
    from ai_coding_harness.agent.middleware.guard import ToolBudgetMiddleware

    budget = ToolBudgetMiddleware(agent="coder", limit=2, warning=1)
    loop = LoopGuardMiddleware(agent="coder", repeats=2)
    handler = _Handler()

    async def dispatch(request):
        return await loop.awrap_tool_call(request, handler)

    context = turn_context()
    request = _request("read_file", {"path": "a"}, "call-1")
    for _ in range(3):
        use_state(context)
        assert (await budget.awrap_tool_call(request, dispatch)).status == "success"
        assert context.guard.tool_attempts == 1
        snapshot = context.guard.checkpoint()
        context = turn_context()
        context.guard = GuardState.restore(snapshot)

    use_state(context)
    next_call = _request("read_file", {"path": "a"}, "call-2")
    assert (await budget.awrap_tool_call(next_call, dispatch)).status == "error"
    assert context.guard.tool_attempts == 2
    with pytest.raises(TurnStop, match="超过 2 次"):
        await budget.awrap_tool_call(_request("read_file", {"path": "b"}, "call-3"), dispatch)

    fresh = turn_context()
    use_state(fresh)
    assert (await budget.awrap_tool_call(request, dispatch)).status == "success"
    assert fresh.guard.tool_attempts == 1 and fresh.guard.aborted is None
