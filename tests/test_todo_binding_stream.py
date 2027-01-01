"""Stable todo identities through native tools, v3 events and pause snapshots."""

import asyncio
import json
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deepagents.middleware.subagents import _build_task_tool
from langchain.agents import create_agent
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, interrupt

from ai_coding_harness.agent.middleware.todo_binding import (
    TODO_BINDING_KEY,
    TODO_DELEGATIONS_KEY,
    TodoBindingMiddleware,
    TodoUpdatesMiddleware,
)
from ai_coding_harness.agent.todo_state import TodoBindings, merge_delegations
from ai_coding_harness.core.stream import TODO_EVENT_KIND
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.server.turn.collector import TurnStreamCollector
from ai_coding_harness.server.turn.continuation import TurnContinuation
from tests.test_todo_binding import ScriptedModel, native_write, request, todos
from tests.turn_context import turn_context
from tests.v3_events import sub_ns, todo_delta, todo_finish, todo_start, tool_start


@pytest.fixture(autouse=True)
def run():
    token = current_logical_run.set("run-1")
    yield
    current_logical_run.reset(token)


def event(op, *, ns=(), run_id="run-1", **data):
    return {"method": "custom", "params": {"namespace": ns, "data": {
        "kind": TODO_EVENT_KIND, "run_id": run_id, "op": op, **data,
    }}}


def bind(call="call-a", task="runtime-a", parent="t2", items=None):
    return event("bind", call_id=call, task_id=task, parent_todo_id=parent,
                 role="coder", todos=items or todos())


def child(task="runtime-a", text="修复实现", status="in_progress"):
    return event("child", ns=sub_ns(task), todos=[{"content": text, "status": status}])


def collector(saved=None, **kwargs):
    return TurnStreamCollector(terms=(), allow_todos=True, show_progress=True,
                               run_id="run-1", saved=saved, **kwargs)


def feed(sink, *events):
    return [part for item in events for part in sink.feed(item)]


@pytest.mark.parametrize("message_id,count", [(5044, 4), (4975, 5)])
def test_reported_shapes_bind_children_to_implementation_item(message_id, count):
    sink = collector()
    items = todos()
    items[1]["content"] = "完成当前任务"
    feed(sink, event("main", todos=items), bind(items=items))
    frames = feed(sink, event("child", ns=sub_ns("runtime-a"), todos=[
        {"content": f"{message_id} 子步骤 {index}", "status": "pending"} for index in range(count)
    ]))
    tree = frames[-1]["items"]
    assert "children" not in tree[0]
    assert len(tree[1]["children"]) == count
    assert tree == sink.snapshot().parts[-1]["items"]
    assert tree == sink.snapshot().record_parts("", ())[-1]["items"]


def test_same_role_out_of_order_and_repeated_delegations_do_not_replace_each_other():
    sink = collector()
    items = [*todos(), {"id": "t3", "content": "另一实施项", "status": "in_progress"}]
    feed(sink, bind(items=items), bind("call-b", "runtime-b", "t3", items),
         child("runtime-b", "B"), child("runtime-a", "A"))
    tree = sink.snapshot().parts[-1]["items"]
    assert tree[1]["children"][0]["content"] == "A"
    assert tree[2]["children"][0]["content"] == "B"
    feed(sink, bind("call-c", "runtime-c", "t2", items), child("runtime-c", "C"),
         child("runtime-a", "A", "completed"))
    tree = sink.snapshot().parts[-1]["items"]
    assert [item["content"] for item in tree[1]["children"]] == ["A", "C"]
    assert len({item["id"] for item in tree[1]["children"]}) == 2


def test_reorder_rename_delete_and_readd_follow_parent_identity():
    sink = collector()
    feed(sink, bind(), child())
    items = list(reversed(todos()))
    items[0]["content"] = "完全不同的标题"
    feed(sink, event("main", todos=items))
    assert sink.snapshot().parts[-1]["items"][0]["children"][0]["content"] == "修复实现"
    feed(sink, event("main", todos=[items[1]]))
    assert all("children" not in item for item in sink.snapshot().parts[-1]["items"])
    feed(sink, event("main", todos=items))
    assert sink.snapshot().parts[-1]["items"][0]["children"]


def test_partial_complete_and_failed_model_arguments_never_confirm_a_tree():
    sink = collector()
    for args in ('{"todos":[{"content":"尚未执行"', json.dumps({"todos": todos()})):
        assert feed(sink, todo_start(), todo_delta(args), todo_finish(todos())) == []
    assert not sink.snapshot().parts
    feed(sink, bind(), child())
    before = deepcopy(sink.snapshot().parts)
    assert feed(sink, todo_start(), todo_finish(todos("completed"))) == []
    assert sink.snapshot().parts == before
    # No role/FIFO fallback exists for an unknown runtime namespace.
    feed(sink, tool_start("task", call_id="unknown", input={"subagent_type": "coder"}))
    assert feed(sink, child("unknown", "错误子树")) == []
    assert sink.snapshot().parts == before


def test_pause_json_roundtrip_rebuilds_alias_with_new_runtime_id_without_duplicates():
    context = turn_context()
    context.todo_bindings.bind("run-1", "runtime-a", "call-a", "t2", "coder")
    sink = collector()
    feed(sink, bind(), child())
    saved = TurnContinuation.from_details(json.loads(json.dumps(
        TurnContinuation.capture(context, sink, ()).to_details(),
    )))
    restored = saved.restore_context(context.session, context.runtime, message="继续")
    assert restored.todo_bindings.calls["call-a"]["parent_todo_id"] == "t2"
    assert not restored.todo_bindings.aliases
    resumed = collector(saved.stream)
    assert resumed.snapshot().parts == sink.snapshot().parts
    assert feed(resumed, child("runtime-a", "旧执行")) == []
    feed(resumed, bind(task="new-runtime"), child("new-runtime", "完成", "completed"))
    children = resumed.snapshot().parts[-1]["items"][1]["children"]
    assert children == [{"id": "call-a.0", "content": "完成", "status": "completed"}]
    assert not any("runtime" in key for key in resumed.todo_checkpoint())


def test_cross_run_and_nested_confirmations_cannot_reuse_parent_relationships():
    sink = collector()
    feed(sink, bind(), child())
    before = deepcopy(sink.snapshot().parts)
    assert feed(sink, event("main", run_id="run-2", todos=[])) == []
    assert feed(sink, event("child", run_id="run-2", ns=sub_ns("runtime-a"), todos=[])) == []
    assert feed(sink, event("child", ns=("tools:runtime-a", "tools:nested"), todos=[])) == []
    assert sink.snapshot().parts == before
    other = TurnStreamCollector(terms=(), allow_todos=True, show_progress=True,
                               run_id="run-2", saved={"todo_state": sink.todo_checkpoint()})
    assert not other.todo_checkpoint()["main"]
    assert not other.todo_checkpoint()["calls"]


def test_historical_snapshot_without_ids_is_read_without_guessing_or_rewriting():
    old = [{"content": "旧父项", "status": "in_progress",
            "children": [{"content": "旧子项", "status": "pending"}]}]
    sink = collector({"parts": [{"kind": "todos", "items": old}]})
    assert sink.snapshot().parts[-1]["items"] == old
    assert feed(sink, child("legacy", "无确定父项")) == []
    assert sink.snapshot().parts[-1]["items"] == old
    feed(sink, event("main", todos=todos()))
    assert sink.snapshot().parts[-1]["items"] == todos()


def test_legacy_todo_snapshot_survives_repeated_pauses_before_new_confirmed_write():
    old = [{"content": "旧父项", "status": "in_progress",
            "children": [{"content": "旧子项", "status": "pending"}]}]
    sink = collector({"parts": [{"kind": "todos", "items": old}]})
    for _ in range(3):
        saved = json.loads(json.dumps({
            "parts": sink.snapshot().parts, "todo_state": sink.todo_checkpoint(),
        }))
        sink = collector(saved)
        assert sink.snapshot().parts[-1]["items"] == old
        assert not sink.todo_checkpoint()["main_set"]
    feed(sink, event("main", todos=[]))
    saved = {"parts": sink.snapshot().parts, "todo_state": sink.todo_checkpoint()}
    assert collector(saved).snapshot().parts[-1]["items"] == []


def test_binding_state_merges_parallel_calls_and_replaces_previous_run():
    a = {"run_id": "run-1", "calls": {"a": {"parent_todo_id": "t2"}}}
    b = {"run_id": "run-1", "calls": {"b": {"parent_todo_id": "t3"}}}
    assert set(merge_delegations(a, b)["calls"]) == {"a", "b"}
    assert merge_delegations(a, {"run_id": "run-2", "calls": {}})["calls"] == {}
    runtime = TodoBindings.restore(a)
    runtime.bind("run-1", "old", "a", "t2", "coder")
    runtime.bind("run-1", "new", "a", "t2", "coder")
    assert runtime.aliases == {"new": "a"}
    runtime.bind("run-2", "third", "a", "t3", "coder")
    assert runtime.checkpoint() == {"run_id": "run-2", "calls": {
        "a": {"parent_todo_id": "t3", "role": "coder"},
    }}


async def test_successful_main_and_child_writes_emit_only_after_native_acknowledgement():
    native = TodoListMiddleware().tools[0]
    events = []
    req = request(native, {"todos": todos()})
    req = req.override(runtime=SimpleNamespace(stream_writer=events.append))
    await TodoBindingMiddleware().awrap_tool_call(req, native_write)
    assert events[-1]["op"] == "main"
    events.clear()
    failed = AsyncMock(return_value=ToolMessage("failed", tool_call_id="call", status="error"))
    await TodoBindingMiddleware().awrap_tool_call(req, failed)
    assert events == []
    req.tool_call["args"]["todos"] = [{"content": "子步骤", "status": "pending"}]
    await TodoUpdatesMiddleware().awrap_tool_call(req, failed)
    assert events == []
    await TodoUpdatesMiddleware().awrap_tool_call(req, native_write)
    assert events[-1]["op"] == "child"


class ChildModel(ScriptedModel):
    def _generate(self, messages, **kwargs):
        if self._label(messages) == "A":
            time.sleep(0.1)
        return self._reply(messages)

    async def _agenerate(self, messages, **kwargs):
        if self._label(messages) == "A":
            await asyncio.sleep(0.1)
        return self._reply(messages)

    @staticmethod
    def _label(messages):
        return next(message.content for message in messages if isinstance(message, HumanMessage))

    def _reply(self, messages):
        label = self._label(messages)
        if not any(isinstance(item, ToolMessage) for item in messages):
            reply = AIMessage(content="", tool_calls=[{"id": "child-write", "name": "write_todos",
                "args": {"todos": [{"content": label, "status": "in_progress"}]}}])
        else:
            reply = AIMessage("完成")
        return ChatResult(generations=[ChatGeneration(message=reply)])


async def collect_graph(graph, data, config, context, sink):
    stream = await graph.astream_events(data, config=config, context=context, version="v3")
    events = []
    async for item in stream:
        events.append(item)
        list(sink.feed(item))
    output = await stream.output()
    interrupts = await stream.interrupts()
    return {**output, **({"__interrupt__": interrupts} if interrupts else {})}, events


async def test_real_native_graph_parallel_child_namespaces_match_execution_ids():
    child_graph = create_agent(ChildModel(responses=[AIMessage("unused")]), middleware=[
        TodoListMiddleware(), TodoUpdatesMiddleware(),
    ]).with_config({"metadata": {"lc_agent_name": "coder"}})
    task = _build_task_tool([{"name": "coder", "description": "编码", "runnable": child_graph}],
                           private_state_keys=frozenset({TODO_BINDING_KEY, TODO_DELEGATIONS_KEY}))
    items = [*todos(), {"id": "t3", "content": "另一实施", "status": "in_progress"}]
    main = ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "write", "name": "write_todos", "args": {"todos": items}}]),
        AIMessage(content="", tool_calls=[
            {"id": "call-a", "name": "task", "args": {"subagent_type": "coder", "description": "A", "parent_todo_id": "t2"}},
            {"id": "call-b", "name": "task", "args": {"subagent_type": "coder", "description": "B", "parent_todo_id": "t3"}},
        ]),
        AIMessage("结束"),
    ])
    graph = create_agent(main, tools=[task], middleware=[TodoListMiddleware(), TodoBindingMiddleware()],
                         checkpointer=InMemorySaver())
    context, sink = turn_context(), collector()
    _output, events = await collect_graph(graph, {"messages": [HumanMessage("执行")]},
                                        {"configurable": {"thread_id": "parallel"}}, context, sink)
    confirmations = [item["params"]["data"] for item in events if item.get("method") == "custom"
                     and item["params"]["data"].get("kind") == TODO_EVENT_KIND]
    assert [item["todos"][0]["content"] for item in confirmations if item["op"] == "child"] == ["B", "A"]
    tree = sink.snapshot().parts[-1]["items"]
    assert tree[1]["children"][0]["content"] == "A"
    assert tree[2]["children"][0]["content"] == "B"
    snapshot = await graph.aget_state({"configurable": {"thread_id": "parallel"}})
    assert set(snapshot.values[TODO_DELEGATIONS_KEY]["calls"]) == {"call-a", "call-b"}
    assert set(context.todo_bindings.aliases.values()) == {"call-a", "call-b"}


async def test_real_native_graph_pause_resume_restores_child_progress():
    @tool
    def approval() -> str:
        """Wait for user approval."""
        return interrupt("继续？")

    child_graph = create_agent(ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "cw1", "name": "write_todos",
            "args": {"todos": [{"content": "已开始", "status": "in_progress"}]}}]),
        AIMessage(content="", tool_calls=[{"id": "pause", "name": "approval", "args": {}}]),
        AIMessage(content="", tool_calls=[{"id": "cw2", "name": "write_todos",
            "args": {"todos": [{"content": "已结束", "status": "completed"}]}}]),
        AIMessage("子任务完成"),
    ]), tools=[approval], middleware=[TodoListMiddleware(), TodoUpdatesMiddleware()])
    task = _build_task_tool([{"name": "coder", "description": "编码", "runnable": child_graph}],
                           private_state_keys=frozenset({TODO_BINDING_KEY, TODO_DELEGATIONS_KEY}))
    graph = create_agent(ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "write", "name": "write_todos", "args": {"todos": todos()}}]),
        AIMessage(content="", tool_calls=[{"id": "call-a", "name": "task",
            "args": {"subagent_type": "coder", "description": "A", "parent_todo_id": "t2"}}]),
        AIMessage("结束"),
    ]), tools=[task], middleware=[TodoListMiddleware(), TodoBindingMiddleware()], checkpointer=InMemorySaver())
    context, sink = turn_context(), collector()
    config = {"configurable": {"thread_id": "resume"}}
    output, _ = await collect_graph(graph, {"messages": [HumanMessage("执行")]}, config, context, sink)
    assert output["__interrupt__"]
    assert sink.snapshot().parts[-1]["items"][1]["children"][0]["status"] == "in_progress"
    saved = TurnContinuation.from_details(json.loads(json.dumps(TurnContinuation.capture(context, sink, ()).to_details())))
    resumed_context = saved.restore_context(context.session, context.runtime, message="继续")
    resumed = collector(saved.stream)
    output, _ = await collect_graph(graph, Command(resume="继续"), config, resumed_context, resumed)
    assert output["messages"][-1].content == "结束"
    kids = resumed.snapshot().parts[-1]["items"][1]["children"]
    assert kids == [{"id": "call-a.0", "content": "已结束", "status": "completed"}]
    snapshot = await graph.aget_state(config)
    assert snapshot.values[TODO_DELEGATIONS_KEY]["calls"]["call-a"]["parent_todo_id"] == "t2"

def test_continuation_redacts_content_and_preserves_identity_without_mutable_aliases():
    sink = TurnStreamCollector(terms=("secret-value",), allow_todos=True, show_progress=True, run_id="run-1")
    items = todos()
    items[1]["content"] = "secret-value"
    feed(sink, bind(items=items), child(text="secret-value"))
    checkpoint = sink.todo_checkpoint()
    assert "secret-value" not in json.dumps(checkpoint)
    assert checkpoint["main"][1]["id"] == "t2"
    assert checkpoint["items"]["call-a"][0]["id"] == "call-a.0"
    frozen = deepcopy(checkpoint)
    feed(sink, bind("call-b", "runtime-b", items=items), child("runtime-b", "later"))
    assert checkpoint == frozen
    parts = sink.snapshot().record_parts("", ("secret-value",))
    assert "secret-value" not in json.dumps(parts)
    assert parts[-1]["items"][1]["id"] == "t2"


def test_qa_never_accepts_confirmed_or_historical_todo_events():
    sink = TurnStreamCollector(terms=(), allow_todos=False, show_progress=True, run_id="run-1")
    assert feed(sink, bind(), child()) == []
    assert not sink.snapshot().parts

async def test_legacy_checkpoint_recovers_by_rewriting_ids_before_new_delegation():
    from langchain_core.runnables import RunnableLambda

    def child_action(state):
        if state["messages"][0].content == "old":
            interrupt("旧检查点审批")
        return {"messages": [AIMessage("完成")]}

    saver = InMemorySaver()
    task = _build_task_tool([{"name": "coder", "description": "编码", "runnable": RunnableLambda(child_action)}])
    config = {"configurable": {"thread_id": "legacy-checkpoint"}}
    legacy = create_agent(ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "old-write", "name": "write_todos", "args": {
            "todos": [{"content": "旧步骤", "status": "in_progress"}]}}]),
        AIMessage(content="", tool_calls=[{"id": "old-task", "name": "task", "args": {
            "subagent_type": "coder", "description": "old"}}]),
        AIMessage("旧流程结束"),
    ]), tools=[task], middleware=[TodoListMiddleware()], checkpointer=saver)
    result = await legacy.ainvoke({"messages": [HumanMessage("执行")]}, config)
    assert result["__interrupt__"]
    current = create_agent(ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "new-write", "name": "write_todos", "args": {"todos": todos()}}]),
        AIMessage(content="", tool_calls=[{"id": "new-task", "name": "task", "args": {
            "subagent_type": "coder", "description": "new", "parent_todo_id": "t2"}}]),
        AIMessage("恢复完成"),
    ]), tools=[task], middleware=[TodoListMiddleware(), TodoBindingMiddleware()], checkpointer=saver)
    output = await current.ainvoke(Command(resume="继续"), config)
    assert output["messages"][-1].content == "恢复完成"
    assert any(isinstance(message, ToolMessage) and message.tool_call_id == "old-task"
               and message.status == "error" for message in output["messages"])
    state = await current.aget_state(config)
    assert state.values[TODO_BINDING_KEY]["todos"] == todos()
    assert set(state.values[TODO_DELEGATIONS_KEY]["calls"]) == {"new-task"}
