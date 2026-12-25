"""Chronological summary boundaries, independent of the retained-history policy."""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import dataclass

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ai_coding_harness.agent.middleware.compaction_boundary import completed_step_boundaries


def _stage_completed(call: dict, result: ToolMessage) -> bool:
    """Recognize positive receipts only. Tool transport success alone is insufficient."""
    if result.status == "error":
        return False
    args, name, text = call["args"], call["name"], result.text
    if name in {"closeWorkTask", "recordTaskSubmission", "bind_and_publish_skill"}:
        payload = _receipt(text)
        if name == "bind_and_publish_skill":
            return bool(
                args.get("name") and payload.get("name") == args["name"]
                and payload.get("version") and not payload.get("sync_pending")
            )
        if not args.get("task_id") or payload.get("task_id") != args["task_id"]:
            return False
        if name == "closeWorkTask":
            return payload.get("ok") is True and payload.get("status") in {"closed", "cancelled", "merged"}
        return (
            bool(args.get("commit_sha"))
            and payload.get("latest_commit_sha") == args["commit_sha"]
        )
    if name == "save_review":
        return bool(re.match(r"^审查已保存：review_id=[1-9]\d*，", text))
    if name == "updatePlanStatus":
        plan_id = args.get("plan_id")
        if not isinstance(plan_id, int) or plan_id <= 0:
            return False
        if args.get("action") == "publish":
            return text.startswith(f"方案 #{plan_id} 已发布。")
        status = {"complete": "done", "fail": "failed"}.get(args.get("action"))
        return bool(status and text in {
            f"方案 {plan_id} 状态已更新为 {status}。", f"方案 {plan_id} 已处于 {status} 状态。",
        })
    if name == "create_pr":
        return bool(re.fullmatch(r"PR 已创建：[^\n]+（编号 [1-9]\d*）", text))
    if name == "handoffTask":
        prefix = f"已交给「{args.get('target_intent')}」形态完成，它回给你的结果：\n\n"
        return text.startswith(prefix) and bool(text[len(prefix):].strip())
    return False


def _receipt(text: str) -> dict:
    try:
        value = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return {}
    if not isinstance(value, dict) or value.get("error") or value.get("ok") is False:
        return {}
    return value


def _phase_change(call: dict, result: ToolMessage) -> bool:
    """A hint for grouping only, never evidence of task acceptance."""
    if result.status == "error":
        return False
    name, args, text = call["name"], call["args"], result.text
    if name == "openWorkTask":
        return bool(_receipt(text).get("task_id"))
    if name == "prepare_pr_review":
        return text.startswith(f"PR #{args.get('number')} 已固定为 ")
    if name == "getPlanDelivery":
        return bool(args.get("plan_id") and _receipt(text).get("plan_id") == args["plan_id"])
    if name == "save_user_preference":
        return _receipt(text).get("effective") == "next_turn"
    if name == "save_repo_memory":
        return text.startswith("仓库记忆已更新：")
    if name == "execute":
        return text.endswith("[Command succeeded with exit code 0]") and bool(re.search(
            r"(?:^|&&|\|\||;)\s*(?:uv run |python -m )?(?:pytest|ruff|mvnw?|gradlew?|"
            r"(?:npm|pnpm|yarn) (?:run )?(?:test|lint|build)|go test|cargo test)\b",
            str(args.get("command", "")),
        ))
    return False


@dataclass
class SourceDocument:
    text: str
    records: list[dict]
    record_ends: list[int]
    turns: list[int]
    stages: list[int]
    phases: list[int]
    batches: list[int]
    batch_starts: list[int]

    @classmethod
    def build(cls, messages: list, records: list[dict]) -> SourceDocument:
        serialized = [json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in records]
        ends, offset = [], 0
        for record in serialized:
            offset += len(record)
            ends.append(offset)
        turns, stages, phases, batches = [], [], [], []
        batch_starts, batch_start = [], 0
        calls, results, stage, phase = {}, set(), False, False
        completed = set(completed_step_boundaries(messages))
        for i, message in enumerate(messages):
            if isinstance(message, HumanMessage) and i:
                turns.append(ends[i - 1])  # Preserve an unfinished previous turn as such.
            if isinstance(message, AIMessage):
                batch_start = ends[i - 1] if i else 0
                calls = {c["id"]: c for c in message.tool_calls}
                results, stage, phase = set(), False, False
                if not calls:
                    turns.append(ends[i])
            elif isinstance(message, ToolMessage):
                if message.tool_call_id not in calls or message.tool_call_id in results:
                    calls = {}
                    continue
                results.add(message.tool_call_id)
                stage = stage or _stage_completed(calls[message.tool_call_id], message)
                phase = phase or _phase_change(calls[message.tool_call_id], message)
                if results == calls.keys():
                    batches.append(ends[i])
                    batch_starts.append(batch_start)
                    if stage or i + 1 in completed:
                        stages.append(ends[i])
                    elif phase:
                        phases.append(ends[i])
            else:
                calls = {}
        if messages:
            turns.append(ends[len(messages) - 1])
        # Snapshots have their own provenance and must never masquerade as messages.
        turns.extend(ends[len(messages):])
        return cls("".join(serialized), records, ends, sorted(set(turns)), stages, phases, batches, batch_starts)

    def preferred_end(self, start: int, maximum: int) -> int:
        for boundaries in (self.turns, self.stages, self.phases, self.batches):
            i = bisect_right(boundaries, maximum) - 1
            if i >= 0 and boundaries[i] > start:
                return boundaries[i]
        # Leave a fitting tool batch for the next fragment. Split its records
        # only when the batch itself cannot fit from the current source start.
        for left, right in zip(self.batch_starts, self.batches, strict=True):
            if start < left < maximum < right:
                return left
        i = bisect_right(self.record_ends, maximum) - 1
        if i >= 0 and self.record_ends[i] > start:
            return self.record_ends[i]
        return maximum

    def context(self, start: int, end: int) -> dict:
        first = bisect_right(self.record_ends, start)
        last = min(bisect_right(self.record_ends, max(start, end - 1)), len(self.records) - 1)
        refs = []
        for i in dict.fromkeys((first, last)):
            record = self.records[i]
            refs.append({k: record[k] for k in (
                "source", "role", "message_id", "name", "tool_call_id", "record_type",
            ) if k in record})
        # Oversized batches may need multiple requests. Keep their identity even
        # when a Tool record is detached from the original AI envelope.
        calls = []
        for i in range(first, -1, -1):
            record = self.records[i]
            if record.get("role") == "ai":
                calls = [{"id": c["id"], "name": c["name"]} for c in record.get("tool_calls", [])]
                break
            if record.get("role") != "tool":
                break
        return {
            "records": refs,
            "tool_calls": calls,
            "starts_inside_record": start != 0 and start not in self.record_ends,
            "ends_inside_record": end not in self.record_ends,
        }
