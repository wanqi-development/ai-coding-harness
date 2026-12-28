"""Periodically persist the output collected for one turn execution."""

import asyncio
import json
import logging

from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.server.output_run_context import current_logical_run, current_notice_writer

from .collector import TurnStreamCollector
from .records import TurnRecords
from .usage import TurnUsage

logger = logging.getLogger(__name__)


class TurnOutputCheckpoint:
    def __init__(
        self,
        *,
        context: TurnContext,
        collector: TurnStreamCollector,
        records: TurnRecords,
        usage: TurnUsage,
        intent: str,
        terms: tuple[str, ...],
        model_role: str,
        interval: float,
    ) -> None:
        self._context = context
        self._collector = collector
        self._records = records
        self._usage = usage
        self._intent = intent
        self._terms = terms
        self._model_role = model_role
        self._interval = interval
        self._run_id = current_logical_run.get()
        self._lock = asyncio.Lock()
        self._last_saved: str | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._run_id and self._task is None:
            self._context.events.workspace_notice = self._notice
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._context.events.workspace_notice = None
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._task = None

    async def save_paused(self) -> None:
        await self.stop()
        await self._save(status="paused")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self._save(status="partial")
            except Exception:
                logger.exception("输出快照任务失败：run_id=%s", self._run_id)

    async def _notice(self, message: str) -> bool:
        writer = current_notice_writer.get()
        if writer is None:
            return False
        safe = self._collector.workspace_notice(message)
        return await self._save(status="partial") and await writer(safe)

    async def _save(self, *, status: str) -> bool:
        async with self._lock:
            return await self._persist(status)

    async def _persist(self, status: str) -> bool:
        if not self._run_id:
            return False
        session = self._context.session
        result = self._collector.snapshot(include_draft=True)
        usage = self._usage.snapshot(
            session, self._intent, self._collector.run_log, accounting=self._context.accounting,
            commit_context=False, model_role=self._model_role,
        )
        extra = {
            "intent": self._intent, "usage": usage,
            "parts": result.record_parts(result.text, self._terms),
        }
        fingerprint = json.dumps([result.text, extra], ensure_ascii=False, sort_keys=True)
        if status == "partial" and fingerprint == self._last_saved:
            return True
        saved = await self._records.save_output_snapshot(
            session, self._run_id, result.text, extra, status=status,
        )
        if saved is not None:
            self._last_saved = fingerprint
        return saved is not None
