"""Native graph context for tests invoking individual tools outside a graph."""

from types import SimpleNamespace

from langgraph.runtime import Runtime

from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace


def turn_context(request=None, task=None, *, session=None, details=None):
    runtime = SimpleNamespace(sandbox=None, backend=SimpleNamespace())
    if task is not None:
        runtime = Workspace(runtime.sandbox, runtime.backend, task).with_task(task, details)
    return TurnContext(session or SimpleNamespace(), runtime, request or TurnRequest())


def bound_context(task):
    session = SimpleNamespace(
        db_id=task.session_id if task else 1, user_id=2, repo=None,
        target_binding=SimpleNamespace(id=task.session_repo_id) if task else None,
    )
    sandbox = SimpleNamespace(id="sandbox", generation=0)
    context = turn_context(session=session)
    context.base_workspace = session, SandboxRuntime(sandbox, object(), 3)
    if task:
        context.bind_workspace(session, Workspace(sandbox, object(), task))
    return context


def tool_config(context):
    return {"configurable": {
        "__pregel_runtime": Runtime(context=context),
    }}
