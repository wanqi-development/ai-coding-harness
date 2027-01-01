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


def _setup(*, stored_plan=None, terms=()):
    context = turn_context(session=SimpleNamespace(public_id="test-turn"))
    collector = TurnStreamCollector(terms=terms, allow_todos=True, show_progress=True)
    graph = TurnGraphState(None, {}, {}, SimpleNamespace(form="coding"), collector)
    records = SimpleNamespace(record=AsyncMock(return_value=42), plan_snapshot=AsyncMock(return_value=stored_plan))
    finalizer = TurnFinalizer(
        manager=None, clarifications=None, records=records,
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


async def test_delivery_keeps_pr_without_computing_chat_diff():
    from ai_coding_harness.agent.pr_state import PrState

    execution, graph, records, finalizer = _setup()
    context = execution.context
    refs = {"head": "feature", "base": "main"}
    context.repository_pr[12] = PrState(number=8, refs=refs)
    frames = await _finish(finalizer, execution, graph, " ")
    assert [frame["type"] for frame in frames] == ["ai", "usage"]
    saved = records.record.await_args.kwargs
    assert "PR #8" in saved["content"]
    assert saved["extra"]["deliveries"] == [{"pr_number": 8, "refs": refs}]
    assert "changes" not in saved["extra"]


async def test_multiple_deliveries_keep_repository_identity_without_chat_diff():
    from ai_coding_harness.agent.pr_state import PrState

    execution, graph, records, finalizer = _setup()
    session = execution.context.session
    session.get_repository = lambda k: SimpleNamespace(repository_id=k + 10, full_name=f"owner/repo{k}")
    for k, n in [(1, 42), (2, 42), (2, 43)]:
        state = execution.context.repository_pr.setdefault(k, PrState())
        state.deliveries[k + 10, n] = {"refs": {"base": "main", "head": f"feature/{n}"}, "task_id": 1}

    frames = await _finish(finalizer, execution, graph, " ")
    extra = records.record.await_args.kwargs["extra"]
    assert len(extra["deliveries"]) == 3
    assert "changes" not in extra and all(f["type"] != "changes" for f in frames)
    assert [(d["repository_id"], d["pr_number"], d["session_repo_id"])
            for d in extra["deliveries"]] == [(11, 42, 1), (12, 42, 2), (12, 43, 2)]


@pytest.mark.parametrize("reason", ["stop", "exception", "cancel"])
async def test_interrupted_delivery_keeps_only_pr_metadata(reason):
    from ai_coding_harness.agent.guard_state import TurnStop

    execution, graph, records, finalizer = _setup()
    records.record_interrupted = AsyncMock()
    execution.context.pr.number = 9
    execution.context.pr.refs = {"head": "topic", "base": "main"}
    if reason == "stop":
        execution.context.guard.aborted = TurnStop("stop")
        frames = await _finish(finalizer, execution, graph, "partial")
        assert frames == [{"type": "ai", "content": "stop"}]
    else:
        exc = RuntimeError("failure") if reason == "exception" else None
        await finalizer.record_interrupted(execution, graph, started_at=0, exc=exc)
    kwargs = records.record_interrupted.await_args.kwargs
    assert kwargs["deliveries"] == [{"pr_number": 9, "refs": execution.context.pr.refs}]
    assert "changes" not in kwargs


async def test_pr_round_does_not_compare_or_sync_repository_cache(monkeypatch):
    from ai_coding_harness.infra import repo_cache
    from tests.test_plan_events import _run, _tool_call

    compare, sync = AsyncMock(), AsyncMock()
    monkeypatch.setattr(repo_cache, "compare", compare)
    monkeypatch.setattr(repo_cache, "sync", sync)
    monkeypatch.setattr(repo_cache, "is_cloned", lambda *_: True)
    out = await _run(_tool_call("create_pr"), pr_refs={"base": "main", "head": "topic"})
    assert all(frame["type"] != "changes" for frame in out)
    assert out[-1]["type"] == "usage"
    compare.assert_not_awaited()
    sync.assert_not_awaited()
