"""Turn and verified tool-stage boundaries for summary model input."""

import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ai_coding_harness.agent.middleware.summary_fragments import SourceDocument


def document(messages):
    records = []
    for m in messages:
        record = {"role": m.type, "content": m.content, "message_id": m.id}
        if isinstance(m, AIMessage):
            record["tool_calls"] = m.tool_calls
        if isinstance(m, ToolMessage):
            record["tool_call_id"] = m.tool_call_id
        records.append(record)
    return SourceDocument.build(messages, records)


def batch(name, args, result, *, parallel=False, error=False):
    calls = [{"id": "first", "name": name, "args": args}]
    if parallel:
        calls.append({"id": "second", "name": "read_file", "args": {}})
    return [AIMessage(content="", tool_calls=calls), ToolMessage(
        content=result if isinstance(result, str) else json.dumps(result),
        tool_call_id="first", status="error" if error else "success",
    )]


def test_complete_turns_take_precedence_over_internal_tool_batches():
    history = [HumanMessage(content="task"), *batch("read_file", {}, "evidence"),
               AIMessage(content="answer"), HumanMessage(content="next"), AIMessage(content="answer")]
    doc = document(history)
    assert doc.preferred_end(0, doc.record_ends[4]) == doc.record_ends[3]
    assert doc.preferred_end(0, len(doc.text)) == len(doc.text)
    assert doc.preferred_end(0, doc.record_ends[2]) == doc.record_ends[2]


@pytest.mark.parametrize(("name", "args", "receipt"), [
    ("recordPlanStep", {"plan_id": 84, "step_id": "s1", "status": "done"},
     {"plan_id": 84, "step_id": "s1", "status": "done", "plan_status": "executing"}),
    ("save_review", {}, "审查已保存：review_id=18，0 项问题，代码版本 abc。"),
    ("create_pr", {}, "PR 已创建：https://example.org/pull/5（编号 5）"),
    ("bind_and_publish_skill", {"name": "demo"}, {"name": "demo", "version": 2}),
    ("handoffTask", {"target_intent": "qa"}, "已交给「qa」形态完成，它回给你的结果：\n\nok"),
    ("updatePlanStatus", {"plan_id": 84, "action": "publish"}, "方案 #84 已发布。请用户查看"),
    ("updatePlanStatus", {"plan_id": 84, "action": "complete"}, "方案 84 状态已更新为 done。"),
    ("closeWorkTask", {"task_id": 19}, {"ok": True, "task_id": 19, "status": "closed"}),
    ("recordTaskSubmission", {"task_id": 19, "commit_sha": "abc"},
     {"task_id": 19, "latest_commit_sha": "abc"}),
])
def test_stage_requires_positive_receipt_and_complete_parallel_batch(name, args, receipt):
    history = batch(name, args, receipt, parallel=True)
    assert document(history).stages == []
    history.append(ToolMessage(content="finished", tool_call_id="second"))
    doc = document(history)
    assert doc.stages == [len(doc.text)]
    history[-2].status = "error"
    assert document(history).stages == []


@pytest.mark.parametrize(("name", "args", "receipt"), [
    ("closeWorkTask", {"task_id": 19}, {"ok": False, "task_id": 19, "status": "closed"}),
    ("closeWorkTask", {"task_id": 19}, {"ok": True, "task_id": 20, "status": "closed"}),
    ("save_review", {}, "审查未保存：失败"),
    ("updatePlanStatus", {"plan_id": 84, "action": "complete"}, "方案 85 状态已更新为 done。"),
    ("recordPlanStep", {"plan_id": 84, "step_id": "s1", "status": "running"},
     {"plan_id": 84, "step_id": "s1", "status": "running", "plan_status": "executing"}),
    ("execute", {}, "passed"), ("create_pr", {}, "PR 已创建，但登记失败"),
    ("create_pr", {}, "PR 已创建：https://example.org/pull/5（编号 5）\nPR 已创建，但登记失败"),
    ("task", {}, "Task failed"), ("handoffTask", {}, "Task failed"),
])
def test_nonterminal_and_failed_operations_do_not_become_stage_boundaries(name, args, receipt):
    assert document(batch(name, args, receipt)).stages == []


def test_oversized_turn_uses_stage_before_later_ordinary_batch():
    history = [HumanMessage(content="task"),
               *batch("save_review", {}, "审查已保存：review_id=18，完成。"),
               *batch("read_file", {}, "evidence"), AIMessage(content="answer")]
    doc = document(history)
    assert doc.preferred_end(0, doc.record_ends[4]) == doc.record_ends[2]


def test_tool_continuations_retain_call_identity():
    doc = document(batch("execute", {}, "x" * 1000))
    context = doc.context(doc.record_ends[0] + 50, len(doc.text) - 10)
    assert context["starts_inside_record"] and context["ends_inside_record"]
    assert context["tool_calls"] == [{"id": "first", "name": "execute"}]
    assert context["records"][0]["tool_call_id"] == "first"


def test_soft_cut_only_for_successful_verification_before_ordinary_batch():
    success = "[Command succeeded with exit code 0]"
    history = [*batch("execute", {"command": "uv run pytest -q"}, success),
               *batch("execute", {"command": "ls"}, success),
               *batch("execute", {"command": "ruff check"}, "failed"), AIMessage(content="end")]
    doc = document(history)
    assert doc.phases == [doc.record_ends[1]]
    assert doc.preferred_end(0, doc.record_ends[5]) == doc.record_ends[1]


def test_unfinished_turns_and_snapshot_provenance_are_preserved():
    history = [HumanMessage(content="first"), HumanMessage(content="second")]
    records = [{"role": m.type, "content": m.content} for m in history]
    records.append({"source": "Persistence Snapshot", "record_type": "plan", "value": {"id": 84}})
    doc = SourceDocument.build(history, records)
    assert doc.turns == doc.record_ends
    assert doc.context(doc.record_ends[-2], len(doc.text))["records"][0]["source"] == "Persistence Snapshot"


def test_batch_is_kept_for_next_fragment_before_splitting_its_records():
    doc = document([HumanMessage(content="task"), *batch("execute", {}, "x" * 1000)])
    maximum = doc.record_ends[1] + 100
    assert doc.preferred_end(0, maximum) == doc.record_ends[0]
    assert doc.preferred_end(doc.record_ends[0], maximum) == doc.record_ends[1]
