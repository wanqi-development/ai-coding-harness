"""Native tool schema, confirmation, delegation and provider serialization contracts."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx
import httpx2
import pytest
from deepagents.middleware.subagents import _build_task_tool
from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelRequest,
    ModelResponse,
    TodoListMiddleware,
    ToolCallRequest,
)
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.runnables.config import var_child_runnable_config
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, Interrupt
from pydantic import BaseModel, Field, ValidationError

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.middleware.assembly import get_middleware
from ai_coding_harness.agent.middleware.delegation_gate import DelegationGateMiddleware
from ai_coding_harness.agent.middleware.todo_binding import (
    TODO_BINDING_KEY,
    TodoBindingMiddleware,
    binding_schema,
)
from ai_coding_harness.agent.tokens.estimator import TokenEstimator
from ai_coding_harness.agent.tokens.model_observation import (
    ObservedChatAnthropic,
    ObservedChatOpenAI,
)
from ai_coding_harness.agent.tokens.registry import TokenizerRegistry, TokenizerSelection
from ai_coding_harness.agent.tokens.tokenizers.local import LocalTokenizer
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.session.task_context import TaskContext
from tests.agent_middleware import middleware_context
from tests.turn_context import bound_context, tool_config


@pytest.fixture(autouse=True)
def logical_run():
    run = current_logical_run.set("run-1")
    config = var_child_runnable_config.set(tool_config(bound_context(
        task=TaskContext(1, 1, "/repo", task_id=16, operation="execute"),
    )))
    yield
    var_child_runnable_config.reset(config)
    current_logical_run.reset(run)


@pytest.fixture
def native_tools():
    return {
        "write_todos": TodoListMiddleware().tools[0],
        "task": _build_task_tool([{
            "name": "coder", "description": "限定的编码角色",
            "runnable": RunnableLambda(lambda state: {"messages": [AIMessage("完成")]}),
        }]),
    }


def todos(status="in_progress"):
    return [
        {"id": "t1", "content": "绑定工作区", "status": "completed"},
        {"id": "t2", "content": "实施修复", "status": status},
    ]


def request(tool, args, *, call_id="call", state=None, siblings=()):
    call = {"name": tool.name, "args": args, "id": call_id, "type": "tool_call"}
    state = deepcopy(state or {"messages": [HumanMessage("修复") ]})
    state.setdefault("messages", []).append(AIMessage(content="", tool_calls=[call, *siblings]))
    return ToolCallRequest(tool=tool, tool_call=call, state=state, runtime=None)


async def native_write(req):
    return Command(update={"todos": req.tool_call["args"]["todos"], "messages": [
        ToolMessage("已保存", tool_call_id=req.tool_call["id"]),
    ]})


async def written_state(native_tools, items=None, call_id="write"):
    req = request(native_tools["write_todos"], {"todos": todos() if items is None else items}, call_id=call_id)
    result = await TodoBindingMiddleware().awrap_tool_call(req, native_write)
    return {**req.state, **result.update, "messages": [*req.state["messages"], *result.update["messages"]]}


async def test_model_schema_extends_only_visible_native_tools_without_mutation(native_tools):
    model = SimpleNamespace()
    req = ModelRequest(model=model, tools=list(native_tools.values()), messages=[], state={})
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage("ok")]))
    await TodoBindingMiddleware().awrap_model_call(req, handler)
    actual = handler.call_args.args[0]
    tools = {tool.name: tool for tool in actual.tools}
    assert "主控待办关联" in actual.system_message.text
    assert "id" in tools["write_todos"].args_schema.model_fields["todos"].annotation.__args__[0].model_fields
    assert "parent_todo_id" in tools["task"].args_schema.model_fields
    assert "parent_todo_id" not in native_tools["task"].args_schema.model_fields
    assert tools["task"].description == native_tools["task"].description
    assert "限定的编码角色" in tools["task"].description
    for key, field in native_tools["task"].args_schema.model_fields.items():
        actual_field = tools["task"].args_schema.model_fields[key]
        assert actual_field.annotation == field.annotation
        assert actual_field.description == field.description
        assert actual_field.metadata == field.metadata
    empty = req.override(tools=[])
    handler.reset_mock()
    await TodoBindingMiddleware().awrap_model_call(empty, handler)
    assert handler.call_args.args[0] is empty


def test_native_pydantic_field_constraints_are_preserved():
    class NativeTodo(BaseModel):
        content: str = Field(min_length=3, description="original content")
        status: str = Field(pattern="^in_progress$", description="original status")

    class NativeWrite(BaseModel):
        todos: list[NativeTodo] = Field(min_length=1, description="original list")

    schema = binding_schema("write_todos", NativeWrite)
    assert schema.model_fields["todos"].description == "original list"
    for value in ([], [{"id": "t1", "content": "x", "status": "in_progress"}],
                  [{"id": "t1", "content": "abc", "status": "pending"}]):
        with pytest.raises(ValidationError):
            schema.model_validate({"todos": value})


@pytest.mark.parametrize("invalid", [
    [{"content": "缺少 ID", "status": "in_progress"}],
    [{"id": "t1", "content": "a", "status": "pending"}] * 2,
    [{"id": "", "content": "a", "status": "pending"}],
    [{"id": "x y", "content": "a", "status": "pending"}],
    [{"id": "x" * 129, "content": "a", "status": "pending"}],
    [{"id": "t1", "content": "a", "status": "invalid"}],
])
async def test_invalid_todos_never_reach_native_tool(native_tools, invalid):
    handler = AsyncMock()
    req = request(native_tools["write_todos"], {"todos": invalid})
    result = await TodoBindingMiddleware().awrap_tool_call(req, handler)
    assert result.status == "error"
    handler.assert_not_awaited()
    assert TODO_BINDING_KEY not in req.state


async def test_write_strips_id_confirms_native_command_and_preserves_control_fields(native_tools):
    original = Command(graph=Command.PARENT, goto="next", resume="resume", update={
        "todos": [{key: value for key, value in item.items() if key != "id"} for item in todos()],
        "messages": [ToolMessage("saved", tool_call_id="call")], "other": 123,
    })
    handler = AsyncMock(return_value=original)
    req = request(native_tools["write_todos"], {"todos": todos()})
    result = await TodoBindingMiddleware().awrap_tool_call(req, handler)
    stripped = handler.call_args.args[0]
    assert stripped.tool is req.tool
    assert all("id" not in item for item in stripped.tool_call["args"]["todos"])
    assert req.tool_call["args"]["todos"] == todos()
    assert result.graph == original.graph and result.goto == original.goto and result.resume == original.resume
    assert result.update["other"] == 123
    assert result.update[TODO_BINDING_KEY] == {"run_id": "run-1", "todos": todos(), "write_call_id": "call"}
    assert TODO_BINDING_KEY not in original.update


@pytest.mark.parametrize("failure", ["error", "missing-ack", "wrong-ack", "wrong-todos", "exception", "interrupt"])
async def test_failed_native_writes_do_not_confirm_state(native_tools, failure):
    req = request(native_tools["write_todos"], {"todos": todos()})
    expected = Command(update={"todos": [], "messages": []})
    if failure == "error":
        expected = ToolMessage("failed", tool_call_id="call", status="error")
    elif failure == "wrong-ack":
        expected.update["messages"] = [ToolMessage("ok", tool_call_id="other")]
    elif failure == "wrong-todos":
        expected.update["messages"] = [ToolMessage("ok", tool_call_id="call")]
    if failure in {"exception", "interrupt"}:
        exc = ValueError("native failed") if failure == "exception" else GraphInterrupt((Interrupt("approval"),))
        with pytest.raises(type(exc)):
            await TodoBindingMiddleware().awrap_tool_call(req, AsyncMock(side_effect=exc))
    else:
        assert await TodoBindingMiddleware().awrap_tool_call(req, AsyncMock(return_value=expected)) is expected
    assert TODO_BINDING_KEY not in req.state


@pytest.mark.parametrize("parent,status", [(None, "in_progress"), ("absent", "in_progress"),
                                         ("t2", "pending"), ("t2", "completed")])
async def test_invalid_parent_never_delegates(native_tools, parent, status):
    state = await written_state(native_tools, todos(status))
    args = {"description": "实施", "subagent_type": "coder"}
    if parent is not None:
        args["parent_todo_id"] = parent
    handler = AsyncMock()
    result = await TodoBindingMiddleware().awrap_tool_call(request(native_tools["task"], args, state=state), handler)
    assert result.status == "error"
    handler.assert_not_awaited()


async def test_valid_coder_delegation_preserves_existing_gate_and_native_return(native_tools):
    state = await written_state(native_tools)
    req = request(native_tools["task"], {
        "description": "实施", "subagent_type": "coder", "parent_todo_id": "t2",
    }, state=state)
    native = Command(update={"messages": [ToolMessage("done", tool_call_id="call")]})
    handler = AsyncMock(return_value=native)

    async def binding(inner):
        return await TodoBindingMiddleware().awrap_tool_call(inner, handler)

    result = await DelegationGateMiddleware().awrap_tool_call(req, binding)
    assert isinstance(result, Command)
    assert result.update["messages"] == native.update["messages"]
    assert result.graph == native.graph and result.goto == native.goto and result.resume == native.resume
    assert result.update["_todo_delegations"]["calls"]["call"]["parent_todo_id"] == "t2"
    assert handler.call_args.args[0].tool_call["args"] == {"description": "实施", "subagent_type": "coder"}
    assert "parent_todo_id" in req.tool_call["args"]


@pytest.mark.parametrize("reason", ["other-run", "missing-run", "no-state", "failed-latest", "same-batch", "mismatched-state"])
async def test_unconfirmed_or_wrong_run_parent_never_delegates(native_tools, reason):
    state = await written_state(native_tools)
    if reason == "other-run":
        current_logical_run.set("run-2")
    elif reason == "missing-run":
        current_logical_run.set(None)
    elif reason == "no-state":
        state.pop(TODO_BINDING_KEY)
    elif reason == "mismatched-state":
        state["todos"] = []
    elif reason == "failed-latest":
        state["messages"].extend([
            AIMessage(content="", tool_calls=[{"name": "write_todos", "args": {"todos": []}, "id": "failed"}]),
            ToolMessage("failed", tool_call_id="failed", status="error"),
        ])
    siblings = [{"name": "write_todos", "args": {"todos": todos()}, "id": "sibling"}] if reason == "same-batch" else []
    req = request(native_tools["task"], {
        "description": "实施", "subagent_type": "coder", "parent_todo_id": "t2",
    }, state=state, siblings=siblings)
    handler = AsyncMock()
    result = await TodoBindingMiddleware().awrap_tool_call(req, handler)
    assert result.status == "error"
    handler.assert_not_awaited()


async def test_renaming_reordering_and_status_updates_keep_identity(native_tools):
    items = todos()
    items.reverse()
    items[0]["content"] = "修复并补充回归"
    state = await written_state(native_tools, items)
    handler = AsyncMock(return_value=ToolMessage("done", tool_call_id="call"))
    req = request(native_tools["task"], {
        "description": "实施", "subagent_type": "coder", "parent_todo_id": "t2",
    }, state=state)
    await TodoBindingMiddleware().awrap_tool_call(req, handler)
    handler.assert_awaited_once()


async def test_binding_completion_requires_confirmed_progress_update_before_coder(native_tools):
    initial = todos("pending")
    initial[0]["status"] = "in_progress"
    state = await written_state(native_tools, initial)
    args = {"description": "实施修复", "subagent_type": "coder", "parent_todo_id": "t2"}
    handler = AsyncMock(return_value=ToolMessage("完成", tool_call_id="coder"))
    blocked = await TodoBindingMiddleware().awrap_tool_call(
        request(native_tools["task"], args, call_id="early", state=state), handler,
    )
    assert blocked.status == "error"
    handler.assert_not_awaited()
    update = request(native_tools["write_todos"], {"todos": todos()}, call_id="progress", state=state)
    result = await TodoBindingMiddleware().awrap_tool_call(update, native_write)
    updated = {**update.state, **result.update,
               "messages": [*update.state["messages"], *result.update["messages"]]}

    async def binding(inner):
        return await TodoBindingMiddleware().awrap_tool_call(inner, handler)

    allowed = await DelegationGateMiddleware().awrap_tool_call(
        request(native_tools["task"], args, call_id="coder", state=updated), binding,
    )
    assert isinstance(allowed, Command)
    assert allowed.update["messages"][0].status != "error"
    handler.assert_awaited_once()


@pytest.mark.parametrize("intent,role,loaded", [("coding", "main", True), ("review", "main", True),
    ("plan", "main", True), ("qa", "main", True), ("skill-manager", "main", True),
    ("coding", "coder", False), ("coding", "planner", False), ("coding", "reviewer", False)])
def test_assembly_expands_only_main_before_preflight(intent, role, loaded):
    stack = get_middleware(middleware_context(role, SimpleNamespace(), intent=intent))
    names = [type(item).__name__ for item in stack]
    assert ("TodoBindingMiddleware" in names) == loaded
    if loaded:
        assert names.index("BoundaryMiddleware") < names.index("TodoBindingMiddleware")
        if "HarnessSummarizationMiddleware" in names:
            assert names.index("TodoBindingMiddleware") < names.index("HarnessSummarizationMiddleware")


class ScriptedModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class LocalRegistry(TokenizerRegistry):
    def select(self, route):
        return TokenizerSelection(LocalTokenizer("fixture", "v1", len), "openai", route.requested_model)


async def test_real_native_write_task_graph_retry_and_private_checkpoint(native_tools, monkeypatch):
    child_inputs = []

    from ai_coding_harness.agent.coder_target import active_coder_target

    def child(state):
        assert active_coder_target.get().task.task_id == 16
        child_inputs.append(state)
        return {"messages": [AIMessage("完成") ]}

    calls = [
        {"name": "write_todos", "args": {"todos": [{"content": "invalid", "status": "in_progress"}]}, "id": "bad"},
        {"name": "write_todos", "args": {"todos": todos()}, "id": "write"},
        {"name": "task", "args": {"description": "实施", "subagent_type": "coder", "parent_todo_id": "t2"}, "id": "task"},
    ]
    replies = iter([*[AIMessage(content="", tool_calls=[call]) for call in calls], AIMessage("结束")])

    async def generate(self, messages, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=next(replies))])

    monkeypatch.setattr(ObservedChatOpenAI, "_agenerate", generate)
    model = ObservedChatOpenAI(model="gpt-4o", api_key="test", base_url="http://127.0.0.1:1/v1")
    graph = build_agent(model=model, backend=None, tools=[], store=None, checkpointer=InMemorySaver(),
                        system_prompt="主控", middleware=[DelegationGateMiddleware(), TodoBindingMiddleware()],
                        subagents=[{"name": "coder", "description": "编码", "runnable": RunnableLambda(child)}])
    config = {"configurable": {"thread_id": "native"}}
    result = await graph.ainvoke({"messages": [HumanMessage("执行")]}, config,
                                context=bound_context(task=TaskContext(1, 1, "/repo", task_id=16, operation="execute")))
    assert result["messages"][-1].content == "结束"
    assert next(msg for msg in result["messages"] if isinstance(msg, ToolMessage)).status == "error"
    snapshot = await graph.aget_state(config)
    assert snapshot.values[TODO_BINDING_KEY]["todos"] == todos()
    assert len(child_inputs) == 1
    assert TODO_BINDING_KEY not in child_inputs[0]
    assert "_todo_delegations" not in child_inputs[0]
    assert snapshot.values["_todo_delegations"]["calls"]["task"]["parent_todo_id"] == "t2"
    assert all("id" not in item for item in snapshot.values["todos"])


async def test_model_hint_shows_only_current_run_confirmed_ids(native_tools):
    state = await written_state(native_tools)
    req = ModelRequest(model=SimpleNamespace(), tools=list(native_tools.values()), messages=[], state=state)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage("ok")]))
    await TodoBindingMiddleware().awrap_model_call(req, handler)
    assert '"id": "t2"' in handler.call_args.args[0].system_message.text
    current_logical_run.set("run-2")
    await TodoBindingMiddleware().awrap_model_call(req, handler)
    assert '"id": "t2"' not in handler.call_args.args[0].system_message.text


async def test_same_batch_multiple_writes_are_rejected_without_confirmation(native_tools):
    req = request(native_tools["write_todos"], {"todos": todos()}, siblings=[
        {"name": "write_todos", "args": {"todos": todos()}, "id": "second"},
    ])
    handler = AsyncMock()
    result = await TodoBindingMiddleware().awrap_tool_call(req, handler)
    assert result.status == "error"
    handler.assert_not_awaited()


async def test_native_task_interrupt_and_resume_keeps_command_semantics(native_tools):
    from langgraph.types import interrupt

    def child(state):
        answer = interrupt("确认继续")
        return {"messages": [AIMessage(answer)]}

    task = _build_task_tool([{"name": "reviewer", "description": "审查", "runnable": RunnableLambda(child)}],
                            private_state_keys=frozenset({TODO_BINDING_KEY}))
    model = ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "write_todos", "args": {"todos": todos()}, "id": "write"}]),
        AIMessage(content="", tool_calls=[{"name": "task", "args": {
            "description": "审查", "subagent_type": "reviewer", "parent_todo_id": "t2"}, "id": "task"}]),
        AIMessage("结束"),
    ])
    graph = create_agent(model, tools=[task], middleware=[TodoListMiddleware(), TodoBindingMiddleware()],
                         checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "interrupt"}}
    paused = await graph.ainvoke({"messages": [HumanMessage("审查")]}, config)
    assert paused["__interrupt__"]
    state = await graph.aget_state(config)
    assert state.values[TODO_BINDING_KEY]["write_call_id"] == "write"
    result = await graph.ainvoke(Command(resume="继续"), config)
    assert result["messages"][-1].content == "结束"
    assert any(isinstance(message, ToolMessage) and message.tool_call_id == "task" and message.content == "继续"
               for message in result["messages"])


async def test_permission_filter_does_not_restore_hidden_tools(native_tools):
    boundary = get_middleware(middleware_context("main", SimpleNamespace(), intent="qa"))[3]
    req = ModelRequest(model=SimpleNamespace(), tools=[native_tools["write_todos"]], messages=[], state={})
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage("ok")]))

    async def binding(inner):
        return await TodoBindingMiddleware().awrap_model_call(inner, handler)

    await boundary.awrap_model_call(req, binding)
    assert handler.call_args.args[0].tools == []


@pytest.mark.parametrize("responses", [False, True])
async def test_openai_provider_payload_matches_token_preview(native_tools, responses):
    import json

    sent = []

    async def transport(req):
        sent.append(json.loads(req.content))
        if responses:
            return httpx.Response(200, json={"id": "resp_test", "object": "response", "created_at": 1,
                "status": "completed", "model": "gpt-4o", "output": [{"id": "msg_test", "type": "message",
                "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]})
        return httpx.Response(200, json={"id": "test", "object": "chat.completion", "created": 1,
            "model": "gpt-4o", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        model = ObservedChatOpenAI(model="gpt-4o", api_key="test", use_responses_api=responses,
                                  http_async_client=client, base_url="https://offline.test/v1")
        model._token_estimator = TokenEstimator(LocalRegistry())
        req = ModelRequest(model=model, tools=list(native_tools.values()), messages=[HumanMessage("执行")],
                           system_message=SystemMessage("系统"), state={})
        native_estimate = model.token_estimation_preview(req)

        async def dispatch(expanded):
            preview = model.token_request_preview(expanded)[1]
            estimate = model.token_estimation_preview(expanded)
            assert estimate.component_tokens["tools"] > native_estimate.component_tokens["tools"]
            messages = [expanded.system_message, *expanded.messages]
            await model.bind_tools(expanded.tools).ainvoke(messages)
            assert sent[-1] == preview
            assert "parent_todo_id" in json.dumps(sent[-1])
            definition = sent[-1]["tools"][0]
            parameters = definition["parameters"] if responses else definition["function"]["parameters"]
            assert "id" in parameters["properties"]["todos"]["items"]["properties"]
            return ModelResponse(result=[AIMessage("ok")])

        await TodoBindingMiddleware().awrap_model_call(req, dispatch)


async def test_anthropic_provider_payload_matches_token_preview(native_tools, monkeypatch):
    import json

    sent = []

    def transport(req):
        sent.append(json.loads(req.content))
        return httpx2.Response(200, json={"id": "msg_test", "type": "message", "model": "claude-test",
            "role": "assistant", "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 2}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(transport)) as client:
        sdk = anthropic.AsyncAnthropic(api_key="test", base_url="https://offline.test", http_client=client)
        monkeypatch.setattr(ObservedChatAnthropic, "_async_client", property(lambda _: sdk))
        model = ObservedChatAnthropic(model="claude-test", api_key="test", base_url="https://offline.test")
        model._token_estimator = TokenEstimator(LocalRegistry())
        req = ModelRequest(model=model, tools=list(native_tools.values()), messages=[HumanMessage("执行")],
                           system_message=SystemMessage("系统"), state={})

        async def dispatch(expanded):
            preview = model.token_request_preview(expanded)[1]
            estimate = model.token_estimation_preview(expanded)
            assert estimate.component_tokens["tools"] > 0
            await model.bind_tools(expanded.tools).ainvoke([expanded.system_message, *expanded.messages])
            assert sent[-1] == preview
            params = sent[-1]["tools"][0]["input_schema"]
            assert "id" in params["properties"]["todos"]["items"]["properties"]
            assert "parent_todo_id" in sent[-1]["tools"][1]["input_schema"]["required"]
            return ModelResponse(result=[AIMessage("ok")])

        await TodoBindingMiddleware().awrap_model_call(req, dispatch)
