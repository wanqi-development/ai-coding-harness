"""Scoped, read-only checkpoint evidence for QA."""

from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from pydantic import BaseModel, Field
from sqlalchemy import select

from ai_coding_harness.db import Database
from ai_coding_harness.db.models import ExecutionRun
from ai_coding_harness.observability.execution_audit import (
    AUDIT_RUN_METADATA_KEY,
    current_recorder,
    sanitize,
)
from ai_coding_harness.tools.context import get_redact_terms

class CheckpointListArgs(BaseModel):
    run_id: UUID = Field(description="Execution run ID from list_execution_runs.")
    before_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Checkpoint cursor returned by the previous page of this run.",
    )
    limit: int = Field(default=3, ge=1, le=8, description="Maximum snapshots to return.")


def _snapshot(item: CheckpointTuple, terms: tuple[str, ...]) -> dict:
    checkpoint = item.checkpoint
    channels = checkpoint.get("channel_values", {})
    messages = []
    for message in (channels.get("messages") or [])[-4:]:
        if not isinstance(message, (AIMessage, HumanMessage, ToolMessage)):
            continue
        content = message.content
        if isinstance(content, list):
            content = " ".join(
                block["text"] for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        entry = {"type": message.type, "text": sanitize(content, terms)[:500]}
        if isinstance(message, AIMessage):
            entry["tool_calls"] = [
                {"name": call["name"], "id": call.get("id")} for call in message.tool_calls[:8]
            ]
        elif isinstance(message, ToolMessage):
            entry["tool_call_id"] = message.tool_call_id
        messages.append(entry)
    return {
        "checkpoint_id": checkpoint["id"],
        "at": checkpoint["ts"],
        "step": item.metadata.get("step"),
        "pending_nodes": [
            name.removeprefix("branch:to:")
            for name, value in channels.items()
            if name.startswith("branch:to:") and value is not None
        ][:12],
        "interrupts": [
            {"task_id": task_id, "channel": channel}
            for task_id, channel, _ in (item.pending_writes or ())
            if channel in {"__interrupt__", "__error__"}
        ][:8],
        "messages": messages,
    }


def build_execution_checkpoint_tool(
    database: Database,
    checkpointer: BaseCheckpointSaver,
    session_id: int,
    thread_id: str,
) -> BaseTool:
    @tool(args_schema=CheckpointListArgs)
    async def list_execution_checkpoints(
        run_id: UUID, before_id: str | None = None, limit: int = 3,
    ) -> dict:
        """Inspect saved graph state when execution events leave a gap in the evidence."""
        key = str(run_id)
        recorder = current_recorder()
        if recorder is not None and key == recorder.run_id:
            return {"error": "请查询此前轮次的检查点。"}
        async with database.session() as db:
            run = await db.scalar(select(ExecutionRun).where(
                ExecutionRun.id == key,
                ExecutionRun.session_id == session_id,
                ExecutionRun.thread_id == thread_id,
            ))
            if run is None:
                return {"error": "未找到当前会话可查看的执行记录。"}
            status = run.status

        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        before = None
        if before_id is not None:
            before = {"configurable": {**config["configurable"], "checkpoint_id": before_id}}
            cursor = await checkpointer.aget_tuple(before)
            if cursor is None or cursor.metadata.get(AUDIT_RUN_METADATA_KEY) != key:
                return {"error": "分页游标不属于该轮次。"}
        terms = get_redact_terms()
        snapshots = [
            _snapshot(item, terms)
            async for item in checkpointer.alist(
                config, filter={AUDIT_RUN_METADATA_KEY: key}, before=before, limit=limit + 1,
            )
        ]
        return {
            "run_id": key,
            "run_status": status,
            "checkpoints": snapshots[:limit],
            "next_before_id": snapshots[limit - 1]["checkpoint_id"] if len(snapshots) > limit else None,
            "evidence_status": (
                "no_attributed_checkpoints" if not snapshots
                else "partial" if status == "running"
                else "available"
            ),
        }

    return list_execution_checkpoints
