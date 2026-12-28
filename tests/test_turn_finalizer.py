from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from ai_coding_harness.server.turn.collector import TurnStreamCollector
from ai_coding_harness.server.turn.execution import TurnExecution
from ai_coding_harness.server.turn.finalizer import TurnFinalizer
from ai_coding_harness.server.turn.graph_runner import TurnGraphState
from tests.turn_context import turn_context
from tests.v3_events import text, todo_finish, todo_start


def _setup(*, last_plan=None, stored_plan=None, terms=()):
    context = turn_context(session=SimpleNamespace(public_id="test-turn"))
    collector = TurnStreamCollector(terms=terms, allow_todos=True, show_progress=True)
    graph = TurnGraphState(None, {}, {}, SimpleNamespace(form="coding"), collector, last_plan)
    records = SimpleNamespace(record=AsyncMock(return_value=42), plan_snapshot=AsyncMock(return_value=stored_plan))
    finalizer = TurnFinalizer(
        manager=None, changes=None, clarifications=None, records=records,
        usage=SimpleNamespace(snapshot=Mock(return_value={}), log_cost=Mock()),
    )
    return TurnExecution(context, "coding", terms), graph, records, finalizer


async def _finish(finalizer, execution, graph, output):
    graph.collector.finish({"messages": [AIMessage(output)]})
    return [frame async for frame in finalizer.finish(
        execution, graph, started_at=0, original_message="继续", clarification_requested=False,
    )]


async def test_whitespace_reply_reports_bound_plan_result_to_stream_and_history():
    execution, graph, records, finalizer = _setup(
        last_plan={"plan_id": 85, "status": "done"},
        stored_plan={"plan_id": 84, "status": "failed", "steps": [
            {"index": 1, "status": "done"}, {"index": 2, "status": "failed"},
        ]},
    )
    execution.context.plan.bind(84)
    todos = [{"content": "执行验收", "status": "in_progress"}]
    list(graph.collector.feed(todo_start()))
    list(graph.collector.feed(todo_finish(todos)))
    frames = await _finish(finalizer, execution, graph, " \t\n ")

    visible = frames[0]["content"]
    assert frames[0]["type"] == "ai"
    assert "方案 #84" in visible and "已阻塞" in visible
    assert "已完成 1/2" in visible and "未通过（#2）" in visible
    assert "#85" not in visible
    records.plan_snapshot.assert_awaited_once_with(execution.context.session, plan_id=84)
    saved = records.record.await_args.kwargs
    assert saved["content"] == saved["summary"] == visible
    assert saved["extra"]["parts"] == [
        {"kind": "text", "content": visible},
        {"kind": "todos", "items": todos},
    ]
    assert frames[-1] == {"type": "usage", "usage": {}, "record_id": 42}


@pytest.mark.parametrize(("output", "empty", "expected"), [
    ("", False, "未取得可确认的执行结论"),
    ("　\n", True, "未取得可确认的执行结论"),
    ("验收说明\n", True, "验收说明\n"),
])
async def test_finalizer_keeps_visible_body_and_explains_empty_results(output, empty, expected):
    execution, graph, records, finalizer = _setup()
    frames = await _finish(finalizer, execution, graph, output)
    visible = frames[0]["content"]

    assert frames[0]["type"] == "ai" and expected in visible
    if output.strip():
        assert visible == output
    assert records.record.await_args.kwargs["content"] == visible
    records.plan_snapshot.assert_not_awaited()


async def test_whitespace_reply_uses_redacted_progress_when_no_result_was_recorded():
    credential = "example-credential-value"
    execution, graph, records, finalizer = _setup(terms=(credential,))
    list(graph.collector.feed(text(f"验证正在运行 {credential}")))
    frames = await _finish(finalizer, execution, graph, " ")

    assert "验证正在运行 [已脱敏]" in frames[0]["content"]
    assert credential not in str(records.record.await_args)


async def test_delivery_diff_uses_its_own_repository_after_tool_returns():
    from ai_coding_harness.agent.pr_state import PrState

    execution, graph, records, finalizer = _setup()
    context = execution.context
    scoped = SimpleNamespace(public_id="test-turn", repository_id=21)
    context.session.for_repository = Mock(return_value=scoped)
    refs = {"head": "feature", "base": "main"}
    context.repository_pr[12] = PrState(number=8, refs=refs)
    finalizer._changes = SimpleNamespace(for_round=AsyncMock(return_value={"files": []}))
    await _finish(finalizer, execution, graph, " ")
    finalizer._changes.for_round.assert_awaited_once_with(scoped, refs)
    context.session.for_repository.assert_called_with(12)
    saved = records.record.await_args.kwargs
    assert "PR #8" in saved["content"]
    assert saved["extra"]["changes"] == {"files": []}


async def test_multiple_deliveries_keep_own_diff_and_identity_in_stream_and_history():
    from ai_coding_harness.agent.pr_state import PrState

    execution, graph, records, finalizer = _setup()
    session = execution.context.session
    session.get_repository = lambda k: SimpleNamespace(repository_id=k + 10, full_name=f"owner/repo{k}")
    session.for_repository = lambda k: SimpleNamespace(key=k)
    for k, n in [(1, 42), (2, 42), (2, 43)]:
        state = execution.context.repository_pr.setdefault(k, PrState())
        state.deliveries[k + 10, n] = {"refs": {"base": "main", "head": f"feature/{n}"}, "task_id": 1}

    async def compare(scoped, refs):
        return {"files": [{"path": str(scoped.key)}], **refs}

    finalizer._changes = SimpleNamespace(for_round=compare)
    frames = await _finish(finalizer, execution, graph, " ")
    extra = records.record.await_args.kwargs["extra"]
    assert len(extra["deliveries"]) == 3
    changes = next(frame["changes"] for frame in frames if frame["type"] == "changes")
    assert changes == extra["changes"]
    assert [(d["repository_id"], d["pr_number"], d["files"][0]["path"])
            for d in [changes, *changes["additional"]]] == [(11, 42, "1"), (12, 42, "2"), (12, 43, "2")]
