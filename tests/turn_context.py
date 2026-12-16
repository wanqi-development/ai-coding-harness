"""Native graph context for tests invoking individual tools outside a graph."""

from types import SimpleNamespace

from langgraph.runtime import Runtime

from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.agent.turn_state import TurnRequest
from ai_coding_harness.session.workspace import Workspace


def turn_context(request=None, task=None, *, session=None, details=None):
    runtime = SimpleNamespace(sandbox=None, backend=SimpleNamespace())
    if task is not None:
        runtime = Workspace(runtime.sandbox, runtime.backend, task).with_task(task, details)
    return TurnContext(session or SimpleNamespace(), runtime, request or TurnRequest())


def tool_config(context):
    return {"configurable": {
        "__pregel_runtime": Runtime(context=context),
    }}
