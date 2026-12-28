import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from ai_coding_harness.server.output_run_context import current_logical_run, current_notice_writer
from ai_coding_harness.server.run_frame_writer import QueuedRunOutput, RunFrameWriter
from ai_coding_harness.server.turn.collector import TurnStreamCollector
from ai_coding_harness.server.turn.output_checkpoint import TurnOutputCheckpoint
from tests.turn_context import turn_context
from tests.v3_events import text


@pytest.mark.parametrize("saved", [7, None])
async def test_workspace_notice_requires_persistence_and_live_flush(saved):
    save = AsyncMock(return_value=saved)
    checkpoint, context, _ = make_checkpoint(save=save)
    checkpoint._interval = 60
    buffer = SimpleNamespace(append=AsyncMock())
    output = QueuedRunOutput(RunFrameWriter(buffer, "key", max_chars=100, flush_seconds=30))
    token = current_notice_writer.set(output.notice)
    checkpoint.start()
    try:
        assert await context.events.workspace_notice("notice") is bool(saved)
        assert {"kind": "progress_text", "content": "notice"} in save.await_args.args[3]["parts"]
        if saved:
            buffer.append.assert_awaited_once_with("key", {"type": "progress_text", "content": "notice"})
        else:
            buffer.append.assert_not_awaited()
    finally:
        await checkpoint.stop()
        current_notice_writer.reset(token)
        await output.finish()


def make_checkpoint(*, run_id="run-1", save, snapshot=None):
    context = turn_context()
    collector = TurnStreamCollector(terms=(), allow_todos=True, show_progress=True)
    list(collector.feed(text("draft")))
    usage = Mock(return_value={"input": 10}, side_effect=snapshot)
    token = current_logical_run.set(run_id)
    try:
        checkpoint = TurnOutputCheckpoint(
            context=context, collector=collector,
            records=SimpleNamespace(save_output_snapshot=save), usage=SimpleNamespace(snapshot=usage),
            intent="coding", terms=(), model_role="coding", interval=0,
        )
    finally:
        current_logical_run.reset(token)
    return checkpoint, context, usage


async def test_checkpoint_retries_unsaved_draft_and_forces_pause_after_deduplication():
    ticks = asyncio.Queue()

    def snapshot(*args, **kwargs):
        ticks.put_nowait(None)
        return {"input": 10}

    save = AsyncMock(side_effect=[None, 7, 7])
    checkpoint, context, usage = make_checkpoint(save=save, snapshot=snapshot)
    original_session = context.session
    rebound_session = SimpleNamespace(public_id="same-session-after-rebinding")
    extra = {"intent": "coding", "usage": {"input": 10}, "parts": []}

    checkpoint.start()
    try:
        for _ in range(3):
            await asyncio.wait_for(ticks.get(), timeout=2)
        assert save.await_args_list == [call(original_session, "run-1", "draft", extra, status="partial")] * 2
        context.session = rebound_session
        await checkpoint.save_paused()
    finally:
        await checkpoint.stop()

    assert save.await_args_list[-1] == call(rebound_session, "run-1", "draft", extra, status="paused")
    assert all(args.kwargs["commit_context"] is False for args in usage.call_args_list)


@pytest.mark.parametrize("paused", [False, True])
async def test_checkpoint_awaits_in_flight_write_cleanup_before_stopping(paused):
    writing = asyncio.Event()
    cancelled = asyncio.Event()

    async def save_snapshot(*args, status):
        if status == "paused":
            assert cancelled.is_set()
            return 7
        writing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    save = AsyncMock(side_effect=save_snapshot)
    checkpoint, _, _ = make_checkpoint(save=save)
    checkpoint.start()
    try:
        await asyncio.wait_for(writing.wait(), timeout=2)
        if paused:
            await checkpoint.save_paused()
        else:
            await checkpoint.stop()
        assert cancelled.is_set()
    finally:
        await checkpoint.stop()

    assert [args.kwargs["status"] for args in save.await_args_list] == (
        ["partial", "paused"] if paused else ["partial"]
    )


async def test_no_snapshot_without_logical_run():
    save = AsyncMock()
    checkpoint, _, usage = make_checkpoint(run_id=None, save=save)
    checkpoint.start()
    await checkpoint.save_paused()
    save.assert_not_awaited()
    usage.assert_not_called()
