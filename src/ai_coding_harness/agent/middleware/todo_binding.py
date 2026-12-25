"""Extend native main-agent tools with validated, run-scoped todo identities."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from functools import lru_cache
from typing import Annotated, Any, NotRequired, get_args, get_type_hints

from langchain.agents.middleware import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.stream.transformers import CustomTransformer
from langgraph.types import Command
from pydantic import BaseModel, Field, ValidationError, create_model

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.todo_state import merge_delegations
from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.core.stream import TASK_TOOL, TODO_EVENT_KIND, TODO_TOOL
from ai_coding_harness.server.output_run_context import current_logical_run

TODO_BINDING_KEY = "_todo_binding"
TODO_DELEGATIONS_KEY = "_todo_delegations"
_ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
_GUIDANCE = """## 主控待办关联
本轮 write_todos 的每项都必须填写唯一、稳定的 id，例如 t1、t2。
同一事项改名、重排或更新状态时沿用原 id，新事项使用新 id。
委派前先把已完成项设为 completed，把本次实施项设为 in_progress，
等待 write_todos 成功返回，再单独调用 task，parent_todo_id 填该实施项的 id。
禁止同批调用 write_todos 和 task。子智能体自己的清单使用原有格式。
"""


class TodoBindingState(AgentState):
    """Confirmed native writes only. Never forward this state to subagents."""

    _todo_binding: Annotated[NotRequired[dict[str, Any]], PrivateStateAttr]
    _todo_delegations: Annotated[NotRequired[dict[str, Any]], PrivateStateAttr, merge_delegations]


def _id_field(description: str):
    return Field(description=description, min_length=1, max_length=128, pattern=_ID)


@lru_cache(maxsize=32)
def binding_schema(name: str, native: type[BaseModel]) -> type[BaseModel]:
    """Inherit the registered schema, including native field metadata and validators."""
    if name == TASK_TOOL:
        return create_model(
            "BoundTaskInput", __base__=native,
            parent_todo_id=(str, _id_field("本轮已成功保存且状态为 in_progress 的主待办 ID。")),
        )
    field = deepcopy(native.model_fields["todos"])
    item_type = get_args(field.annotation)[0]
    if isinstance(item_type, type) and issubclass(item_type, BaseModel):
        item = create_model(
            "BoundTodo", __base__=item_type,
            id=(str, _id_field("主待办的稳定唯一 ID，改名、重排和状态更新时沿用。")),
        )
    else:
        # The native tool uses a TypedDict. Preserve its annotated field constraints.
        fields = {
            key: (annotation, Field(description={
                "content": "The content/description of the todo item.",
                "status": "The current status of the todo item.",
            }.get(key, key)))
            for key, annotation in get_type_hints(item_type, include_extras=True).items()
        }
        item = create_model(
            "BoundTodo", **fields,
            id=(str, _id_field("主待办的稳定唯一 ID，改名、重排和状态更新时沿用。")),
        )
    field.description = field.description or "完整的主控待办清单，每项带稳定 ID、内容和状态。"
    return create_model("BoundWriteTodosInput", __base__=native, todos=(list[item], field))


def _native_schema(tool: BaseTool) -> type[BaseModel]:
    schema = tool.args_schema
    if not isinstance(schema, type) or not issubclass(schema, BaseModel):
        raise TypeError(f"{tool.name} requires a native Pydantic args_schema")
    return schema


def _value(state: Any, key: str, default: Any = None) -> Any:
    return state.get(key, default) if isinstance(state, Mapping) else getattr(state, key, default)


def _batch(request: ToolCallRequest) -> list[dict[str, Any]]:
    return next((message.tool_calls for message in reversed(_value(request.state, "messages", []) or [])
                 if isinstance(message, AIMessage) and any(
                     call.get("id") == request.tool_call.get("id") for call in message.tool_calls
                 )), [])


def _error(request: ToolCallRequest, text: str) -> ToolMessage:
    return ToolMessage(content=text, name=request.tool_call["name"],
                       tool_call_id=request.tool_call.get("id") or "", status="error")


def _acknowledged(result: Any, call_id: str) -> bool:
    messages = result.update.get("messages", []) if isinstance(result, Command) and isinstance(result.update, dict) else [result]
    return (any(isinstance(message, ToolMessage) and message.tool_call_id == call_id
                and message.status != "error" for message in messages)
            and not any(isinstance(message, ToolMessage) and message.status == "error" for message in messages))


def _publish(request: ToolCallRequest, **data: Any) -> None:
    runtime = request.runtime
    if runtime is not None and callable(getattr(runtime, "stream_writer", None)):
        runtime.stream_writer({"kind": TODO_EVENT_KIND, "run_id": current_logical_run.get(), **data})


class TodoUpdatesMiddleware(AgentMiddleware, MiddlewareProvider):
    """Confirm native child lists after execution, without changing their tool schema."""

    transformers = (CustomTransformer,)

    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return not context.is_main

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        if (request.tool_call["name"] == TODO_TOOL and isinstance(result, Command)
                and isinstance(result.update, dict)
                and _acknowledged(result, request.tool_call.get("id") or "")
                and result.update.get("todos") == request.tool_call["args"].get("todos")):
            _publish(request, op="child", todos=result.update["todos"])
        return result


class TodoBindingMiddleware(AgentMiddleware, MiddlewareProvider):
    state_schema = TodoBindingState
    transformers = (CustomTransformer,)

    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.is_main

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        tools = []
        extended = False
        for tool in request.tools:
            if isinstance(tool, BaseTool) and tool.name in {TODO_TOOL, TASK_TOOL}:
                tool = tool.model_copy(update={
                    "args_schema": binding_schema(tool.name, _native_schema(tool)),
                })
                extended = True
            tools.append(tool)
        if not extended:
            return await handler(request)
        base = request.system_message
        blocks = list(base.content_blocks) if base else []
        blocks.append({"type": "text", "text": _GUIDANCE})
        binding = _value(request.state, TODO_BINDING_KEY, {}) or {}
        if current_logical_run.get() and binding.get("run_id") == current_logical_run.get():
            blocks.append({"type": "text", "text": "本轮已成功保存的主清单\n"
                           + json.dumps(binding.get("todos", []), ensure_ascii=False)})
        return await handler(request.override(tools=tools, system_message=SystemMessage(content=blocks)))

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        name = request.tool_call["name"]
        if name not in {TODO_TOOL, TASK_TOOL} or request.tool is None:
            return await handler(request)
        run_id = current_logical_run.get()
        if not run_id:
            return _error(request, "缺少本轮 run_id，无法确认主待办关联，本次工具未执行。")
        try:
            parsed = binding_schema(name, _native_schema(request.tool)).model_validate(
                request.tool_call["args"],
            )
        except ValidationError as exc:
            # Locations are useful for correction. Never echo user input values.
            fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
            return _error(request, f"主待办参数无效，请检查 {fields}，本次工具未执行。")

        arguments = dict(request.tool_call["args"])
        batch = _batch(request)
        if name == TASK_TOOL:
            if any(call["name"] == TODO_TOOL for call in batch):
                return _error(request, "请等待 write_todos 成功后再单独调用 task，禁止同批更新和委派。")
            binding = _value(request.state, TODO_BINDING_KEY, {}) or {}
            if binding.get("run_id") != run_id:
                return _error(request, "本轮尚无成功保存的带 ID 主清单，请先调用 write_todos。")
            confirmed = [{key: value for key, value in todo.items() if key != "id"}
                         for todo in binding.get("todos", [])]
            if _value(request.state, "todos") != confirmed:
                return _error(request, "主清单与已确认的 ID 状态不一致，请重新调用 write_todos。")
            # A failed latest update cannot reuse an earlier successful write.
            latest = next((call for message in reversed(_value(request.state, "messages", []) or [])
                           if isinstance(message, AIMessage) for call in reversed(message.tool_calls)
                           if call["name"] == TODO_TOOL), None)
            if latest is None or latest.get("id") != binding.get("write_call_id"):
                return _error(request, "最新主清单尚未成功保存，请重试 write_todos 后再委派。")
            parent = next((todo for todo in binding.get("todos", [])
                           if todo["id"] == parsed.parent_todo_id), None)
            if parent is None or parent["status"] != "in_progress":
                return _error(request, "parent_todo_id 必须指向本轮主清单中 in_progress 的待办，请先更新清单。")
            arguments.pop("parent_todo_id")
            call_id = request.tool_call["id"]
            role = str(arguments.get("subagent_type") or "")
            task_id = str(getattr(getattr(request.runtime, "execution_info", None), "task_id", "") or "")
            context = getattr(request.runtime, "context", None)
            if isinstance(context, TurnContext):
                context.todo_bindings.bind(run_id, task_id, call_id, parsed.parent_todo_id, role)
            # Register before native execution, including every resumed invocation.
            _publish(request, op="bind", task_id=task_id, call_id=call_id,
                     parent_todo_id=parsed.parent_todo_id, role=role, todos=binding["todos"])
            result = await handler(request.override(tool_call={**request.tool_call, "args": arguments}))
            if _acknowledged(result, call_id):
                update = {TODO_DELEGATIONS_KEY: {"run_id": run_id, "calls": {
                    call_id: {"parent_todo_id": parsed.parent_todo_id, "role": role},
                }}}
                if isinstance(result, Command) and isinstance(result.update, dict):
                    return replace(result, update={**result.update, **update})
                return Command(update={"messages": [result], **update})
            return result

        todos = parsed.model_dump()["todos"]
        if len({todo["id"] for todo in todos}) != len(todos):
            return _error(request, "主待办 id 重复，请为不同事项使用唯一 ID。")
        if sum(call["name"] == TODO_TOOL for call in batch) > 1:
            return _error(request, "请单独更新一次 write_todos，禁止同批多次覆盖主清单。")
        arguments["todos"] = [{key: value for key, value in todo.items() if key != "id"}
                              for todo in todos]
        result = await handler(request.override(tool_call={**request.tool_call, "args": arguments}))
        # Keep native Command semantics. Confirm only a successful, matching state write.
        if isinstance(result, Command) and isinstance(result.update, dict):
            messages = result.update.get("messages", [])
            acknowledged = any(isinstance(message, ToolMessage)
                               and message.tool_call_id == request.tool_call.get("id")
                               and message.status != "error" for message in messages)
            failed = any(isinstance(message, ToolMessage) and message.status == "error"
                         for message in messages)
            if acknowledged and not failed and result.update.get("todos") == arguments["todos"]:
                _publish(request, op="main", todos=todos)
                return replace(result, update={**result.update, TODO_BINDING_KEY: {
                    "run_id": run_id, "todos": todos, "write_call_id": request.tool_call["id"],
                }})
        return result
