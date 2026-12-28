"""The collector and persisted approval continuation do not require a running graph."""

import json

import pytest
from langchain_core.messages import AIMessage

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.plan_state import PlanState
from ai_coding_harness.agent.pr_state import PrReviewTarget, PrState
from ai_coding_harness.agent.turn_context import TurnRequest
from ai_coding_harness.core.stream import RUN_EVENT_KIND
from ai_coding_harness.safety.credential_pii import (
    CREDENTIAL_REDACTION,
    build_credential_middleware,
)
from ai_coding_harness.server.turn.collector import StreamSignal, ToolFinished, TurnStreamCollector
from ai_coding_harness.server.turn.continuation import TurnContinuation
from tests.turn_context import turn_context
from tests.v3_events import (
    message_finish,
    message_start,
    messages,
    reasoning,
    text,
    tool_finish,
    tool_start,
)


def _collector(**kwargs) -> TurnStreamCollector:
    return TurnStreamCollector(terms=(), allow_todos=True, show_progress=True, **kwargs)


def test_checkpoint_keeps_only_binding_identity_and_does_not_grant_execution():
    import json
    from types import SimpleNamespace

    from ai_coding_harness.server.turn.continuation import TurnContinuation
    from ai_coding_harness.session.task_context import TaskContext

    task = TaskContext(1, 4, "/old/checkout", task_id=9, plan_id=79, branch="feature/test",
                       base_ref="main", operation="verify")
    plan = PlanState(plan_id=88)
    assert task.task_id == 9 and task.plan_id == 79 and task.delivery_only
    assert task.session_repo_id == 4 and plan.confirmed_plan_id is None
    collector = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
        run_log=SimpleNamespace(usage_snapshot=dict),
    )
    context = turn_context(task=task)
    context.plan = plan
    context.task_id = task.task_id
    snapshot = TurnContinuation.capture(context, collector, ()).to_details()
    encoded = json.dumps(snapshot)
    assert "/old/checkout" not in encoded and "old summary" not in encoded
    assert "work_task_id" not in encoded and "execution_plan_id" not in encoded
    saved = TurnContinuation.from_details(json.loads(encoded))
    assert saved.workspace_checkpoint() == task.checkpoint()
    assert "work_target_binding_failed" not in saved.state["runtime_state"]
    resumed = saved.restore_context(context.session, context.runtime, message="continue")
    assert resumed.binding_version == 2
    assert saved.state.pop("graph_version") == 2
    assert saved.state.pop("binding_mode") == "direct"
    assert saved.workspace_checkpoint() == task.checkpoint()  # phase three snapshot
    saved.state.pop("binding_version")
    assert saved.restore_context(context.session, context.runtime, message="continue").binding_version == 2
    assert resumed.retry_scope == context.retry_scope
    assert turn_context().retry_scope != context.retry_scope
    assert resumed.plan.plan_id == 88 and not hasattr(resumed, "task_context")


def test_parallel_tools_keep_their_names_and_emit_signals_after_their_frames():
    collector = _collector()
    events = [
        tool_start("task", call_id="a", input={"subagent_type": "coder"}),
        tool_start("read_file", call_id="b"),
        tool_finish(call_id="b", output="read"),
        tool_finish(call_id="a", output="built"),
    ]
    items = [item for event in events for item in collector.feed(event)]
    assert [item["name"] for item in items if isinstance(item, dict)] == [
        "task",
        "read_file",
        "read_file",
        "task",
    ]
    assert items[3:5] == [StreamSignal.USAGE_CHANGED, ToolFinished("read_file")]
    assert items[5]["agent"] == "coder"
    assert items[6:] == [StreamSignal.USAGE_CHANGED, ToolFinished("task")]


def test_final_output_is_separate_from_progress_and_reasoning_is_not_persisted():
    collector = _collector()
    list(collector.feed(text("过程")))
    list(collector.feed(tool_start("read_file")))
    list(collector.feed(text("最终回复")))
    (thought,) = collector.feed(reasoning("临时思考"))
    assert thought["type"] == "reasoning"
    trace = {"kind": RUN_EVENT_KIND, "node_kind": "model", "data": {"part": "reasoning"}}
    assert list(collector.feed({"method": "custom", "params": {"data": trace}})) == [
        {"type": "run", "run": trace}
    ]
    collector.finish({"messages": [AIMessage("最终回复")]})
    result = collector.snapshot()
    assert result.progress == ["过程"]
    assert result.text == "最终回复" and not result.run_events
    assert result.record_parts(result.text, ()) == [
        {"kind": "progress_text", "content": "过程"},
        {"kind": "text", "content": "最终回复"},
    ]


@pytest.mark.parametrize("length", [74, 128, 133, 758, 7824])
def test_pii_stream_completes_progress_and_does_not_save_partial_final_answer(length):
    collector = _collector()
    transformer = build_credential_middleware(("demo-value",)).transformers[0]()

    def collect(kind, chunks):
        delta = text if kind == "text" else reasoning
        frames = [
            message_start(),
            messages("content-block-start", index=0, payload={"content": {"type": kind, kind: ""}}),
            *(delta(chunk) for chunk in chunks),
            messages(
                "content-block-finish",
                index=0,
                payload={"content": {"type": kind, kind: "".join(chunks)}},
            ),
            message_finish(),
        ]
        output = []
        for frame in frames:
            transformer.process(frame)
            output.extend(item for item in collector.feed(frame) if isinstance(item, dict))
        return "".join(item["content"] for item in output)

    assert collect("reasoning", ["思考", "过程"]) == "思考过程"
    opening = "先核对" + "表" * (length - 4) + "。"
    assert collect("text", [opening[:5], opening[5:]]) == opening
    list(collector.feed(tool_start("read_file")))
    prefix = "正文" * 100
    answer = prefix + CREDENTIAL_REDACTION + "结束。"
    assert collect("text", [prefix + "demo-", "value结束。"]) == answer
    collector.finish({"messages": [AIMessage(answer)]})
    assert collector.snapshot().record_parts(answer, ()) == [
        {"kind": "progress_text", "content": opening},
        {"kind": "text", "content": answer},
    ]


def test_approval_snapshot_round_trip_restores_usage_and_replay_state():
    collector = _collector()
    list(collector.feed(message_finish(usage={"input_tokens": 10, "output_tokens": 2})))
    list(collector.feed(tool_start("execute", call_id="resume-call")))
    context = turn_context(TurnRequest(message="继续", previous_intent="coding", dialogue=[{"role": "user", "content": "旧消息"}]))
    context.accounting.intent_usage.update(input=20, output=2, calls=1)
    context.accounting.count_model("main")
    context.accounting.count_tool("coder", "resume-call", task_id="first-task")
    context.accounting.last_usage_frame = 123.0
    pr = PrState(number=2, review_id=5, review_payload={"review_id": 5})
    pr.refs = {"base": "main", "head": "feature/test"}
    guard = GuardState(validation_version="version", last_validation="passed")
    assert guard.note_attempt("coder", "resume-call")
    assert guard.note_call("execute", {}, "coder", call_id="resume-call") == 1
    assert guard.should_notify("coder", 1)
    pr.review_snapshot_dirs.add("snapshot")
    pr.review_targets[11, 2] = PrReviewTarget(2, "main", "base", "feature/test", "head", "snapshot")
    plan = PlanState(plan_id=7, confirmed_plan_id=6, awaiting_confirmation_id=8)
    plan.record_attempt(6, "S1", 2)
    context.guard, context.plan, context.pr = guard, plan, pr
    context.expired_credential_names = {"42": ["TOKEN"]}
    paused = TurnContinuation.capture(context, collector, ())
    payload = json.loads(json.dumps(paused.to_details()))
    assert set(payload["state"]["intent_context"]) == {"previous_intent", "dialogue"}
    payload["state"]["pr_state_known"] = True  # legacy field
    payload["state"]["delivery"] = {"request": {"create_pr": True}}  # legacy payload
    resumed = TurnContinuation.from_details(payload)

    restored = resumed.restore_context(
        context.session, context.runtime, message="继续",
    )
    assert restored.expired_credential_names == {"42": ["TOKEN"]}
    assert restored.execution_audit is None
    assert restored.request == context.request and restored.plan == plan
    restored_plan = restored.plan
    restored_plan.record_attempt(6, "S2", 1)
    restored_plan.repaired(6, ["S2"])
    assert restored_plan.attempt_count(6, "S2") == 0
    assert restored_plan.attempt_count(6, "S1") == 2
    assert restored.accounting.intent_usage == {"input": 20, "output": 2, "calls": 1}
    restored.accounting.count_tool("coder", "resume-call", task_id="first-task")
    restored.accounting.count_tool("coder", "resume-call", task_id="second-task")
    restored.accounting.count_tool("planner", "resume-call")
    assert restored.accounting.calls_by_role == {"main": (1, 0), "coder": (0, 2), "planner": (0, 1)}
    assert restored.accounting.last_usage_frame is None
    replay = restored.guard
    assert replay.validation_version == "version" and replay.last_validation == "passed"
    assert not replay.should_notify("coder", 1)
    assert not replay.note_attempt("coder", "resume-call")
    assert replay.note_call("execute", {}, "coder", call_id="resume-call") == 0
    assert replay.note_attempt("coder", "new-call")
    assert replay.note_call("execute", {}, "coder", call_id="new-call") == 2
    restored_pr = restored.pr
    assert restored_pr == pr
    assert restored_pr.review_lock is not pr.review_lock
    assert resumed.pr_refs == pr.refs
    continued = _collector(saved=resumed.stream)
    assert continued.run_log.usage_snapshot()["totals"] == {"input": 10, "output": 2, "calls": 1}


@pytest.mark.parametrize("legacy", [False, True])
def test_publish_interrupt_persists_and_restores_repeat_counts(legacy):
    context = turn_context(TurnRequest(message="发布 Skill"))
    guard = GuardState()
    args = {"name": "frontend-design"}
    assert guard.note_call("run_skill_trial", args, "main", input_version="rev-1") == 1
    assert guard.note_call("run_skill_trial", args, "main", input_version="rev-1") == 2
    collector = _collector()
    list(collector.feed(tool_start("run_skill_trial", call_id="trial", input=args)))
    list(collector.feed(tool_finish(call_id="trial", output="passed")))

    context.guard = guard
    payload = TurnContinuation.capture(context, collector, ()).to_details()
    if legacy:
        payload["state"]["counts"] = {
            "\x00".join(("main", "run_skill_trial", "rev-1", json.dumps(args))): 2,
        }
    else:
        # A raw NUL becomes a prohibited Unicode escape in PostgreSQL JSONB.
        assert r"\u0000" not in json.dumps(payload)
    saved = TurnContinuation.from_details(json.loads(json.dumps(payload)))
    restored = saved.restore_context(context.session, context.runtime, message="继续").guard
    assert restored.note_call("run_skill_trial", args, "main", input_version="rev-1") == 3
    assert restored.note_call("run_skill_trial", args, "main", input_version="rev-2") == 1


async def test_preference_reads_survive_approval_without_storing_contents():
    from types import SimpleNamespace

    from langgraph.store.memory import InMemoryStore

    from ai_coding_harness.backends.user_preferences import UserPreferenceStore

    store = InMemoryStore()
    preferences = UserPreferenceStore(store, 1)
    for i in range(6):
        await preferences.save(f"git.rule_{i}", "正文" * 200)
    context = turn_context(session=SimpleNamespace(user_id=1))
    await context.preferences.load(store, 1)
    for key in ("git.rule_4", "git.rule_5"):
        assert context.preferences.lookup(1, key)["status"] == "read"
    checkpoint = json.dumps(TurnContinuation.capture(context, _collector(), ()).to_details(), ensure_ascii=False)
    assert "正文" not in checkpoint
    await preferences.save("git.rule_5", "新版" * 200)
    resumed = TurnContinuation.from_details(json.loads(checkpoint)).restore_context(
        context.session, context.runtime, message="继续",
    )
    snapshot = await resumed.preferences.load(store, 1)
    assert snapshot.endswith("未加载的 key:\ngit.rule_5")
    assert resumed.preferences.lookup(1, "git.rule_4")["status"] == "already_loaded"
    assert resumed.preferences.lookup(1, "git.rule_5")["status"] == "read"


def test_plan_retry_budget_survives_multiple_interrupts_and_legacy_snapshot():
    plan = PlanState.restore({"plan_id": 79, "runtime_state": {"awaiting_plan_confirmation_id": 79}})
    plan.bind(79, delivery_only=True)
    assert plan.confirmed_plan_id is None and plan.awaiting_confirmation_id == 79
    plan.bind(79)
    assert plan.awaiting_confirmation_id is None
    plan.plan_id = 81
    for count in (1, 2):
        plan.record_attempt(79, "S1", count)
        context = turn_context()
        context.plan = plan
        snapshot = TurnContinuation.capture(context, _collector(), ())
        saved = TurnContinuation.from_details(json.loads(json.dumps(snapshot.to_details())))
        plan = saved.restore_context(context.session, context.runtime, message="继续").plan
        assert plan.attempt_count(79, "S1") == count
        assert plan.attempt_count(81, "S1") == 0
        assert plan.confirmed_plan_id == 79 and plan.plan_id == 81


def test_handoff_checkpoint_preserves_nested_interrupt_identity_without_live_callback():
    context = turn_context()
    ordinal = context.handoff.reserve(1)
    context.handoff.usage_sink = lambda usage: None
    context.handoff.approval = {
        "tool_call_id": "call-1", "ordinal": ordinal, "intent": "coding",
        "payload": {"approval_id": "second"}, "interrupt_id": "interrupt-2",
        "previous": [{"approval_id": "first"}],
    }
    checkpoint = TurnContinuation.capture(context, _collector(), ())
    saved = TurnContinuation.from_details(json.loads(json.dumps(checkpoint.to_details())))
    handoff = saved.restore_context(context.session, context.runtime, message="继续").handoff
    assert handoff.usage_sink is None
    assert handoff.pending_for("other") is None
    assert handoff.pending_for("call-1") == context.handoff.approval
    assert handoff.count == 1
    handoff.approval = None
    assert handoff.reserve(1) is None
    assert handoff.reserve(2) == 2


def test_context_restore_rebuilds_runtime_resources_and_audit():
    from types import SimpleNamespace

    from langchain_core.runnables.config import var_child_runnable_config

    from ai_coding_harness.observability.execution_audit import current_recorder
    from tests.turn_context import tool_config

    source = turn_context()
    source.execution_audit = SimpleNamespace(run_id="audit-1")
    source.expired_credential_names = {"7": ["API_KEY"]}
    token = var_child_runnable_config.set(tool_config(source))
    try:
        assert current_recorder() is source.execution_audit
        saved = TurnContinuation.capture(source, _collector(), ())
    finally:
        var_child_runnable_config.reset(token)
    saved = TurnContinuation.from_details(json.loads(json.dumps(saved.to_details())))
    replacement = turn_context()
    restored = saved.restore_context(replacement.session, replacement.runtime, message="继续")
    assert "audit_run_id" not in saved.to_details()
    assert restored.execution_audit is None
    assert restored.runtime is replacement.runtime
    assert restored.expired_credential_names == {"7": ["API_KEY"]}
    assert replacement.expired_credential_names == {}
    assert current_recorder() is None
