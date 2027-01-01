"""Repository-scoped LangGraph checkpoints. Only explicit application savepoints are persisted."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver, empty_checkpoint
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_coding_harness.db.dao.repository_memory import get_memory_state, require_memory_writer

from .memory_diagnostics import PlanFailure
from .memory_progress import record as log_event


class CheckpointLost(ValueError):
    """The caller no longer owns the repository refresh."""


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository_id: int
    version: int
    refresh_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    base_ref: str
    previous: str | None
    signature: str
    target: str
    progress: str | None = None
    plan_failure: PlanFailure | None = None


@dataclass(frozen=True)
class RepositoryCheckpoint:
    database: object
    saver: BaseCheckpointSaver
    repository_id: int
    version: int
    base_ref: str
    previous: str | None
    refresh_id: str = field(default_factory=lambda: uuid4().hex)

    @property
    def thread_id(self):
        return f"repository-memory:{self.repository_id}"

    @property
    def config(self):
        return {"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}}

    async def _read(self):
        snapshot = await self.saver.aget_tuple(self.config)
        if snapshot is None:
            return None
        raw = snapshot.checkpoint["channel_values"].get("progress")
        try:
            record = Record.model_validate_json(raw)
        except ValidationError:
            return None
        if record.repository_id != self.repository_id:
            raise CheckpointLost("恢复记录不属于本仓库。")
        return record

    async def _write(self, record):
        # One stable slot and one inline JSON string. No per-superstep blobs,
        # raw Send payloads, callbacks, messages or model objects.
        snapshot = empty_checkpoint()
        snapshot["id"] = "current"
        snapshot["channel_values"] = {"progress": record.model_dump_json()}
        snapshot["channel_versions"] = {"progress": 1}
        await self.saver.aput(self.config, snapshot, {"source": "update", "step": self.version},
                              snapshot["channel_versions"])

    @asynccontextmanager
    async def _writer(self):
        # The same row lock fences claim takeover, concurrent sibling writes and cleanup.
        async with self.database.session() as db:
            await require_memory_writer(db, repository_id=self.repository_id, version=self.version,
                                        base_ref=self.base_ref, previous=self.previous)
            yield

    async def begin(
        self, target: str, signature: str, *, force: bool, legacy_signature: str | None = None,
    ) -> str | None:
        async with self._writer():
            old = await self._read()
            if old and old.version >= self.version:
                raise CheckpointLost("当前刷新权已被使用。")
            compatible = (
                old and not force and old.base_ref == self.base_ref
                and old.previous == self.previous and old.signature in (signature, legacy_signature)
            )
            record = Record(
                repository_id=self.repository_id, version=self.version, base_ref=self.base_ref,
                previous=self.previous, refresh_id=self.refresh_id, signature=signature,
                target=target, progress=old.progress if compatible else None,
            )
            await self._write(record)
            log_event("checkpoint_begin", inherited=bool(record.progress),
                      previous_refresh_id=old.refresh_id if compatible else "-")
            return record.progress

    async def update(self, transform, *, point="batch", plan_failure: PlanFailure | None = None):
        async with self._writer():
            record = await self._read()
            if (not record or record.version != self.version
                    or record.refresh_id != self.refresh_id):
                raise CheckpointLost("仓库记忆恢复记录已被替换。")
            record.progress = transform(record.progress)
            record.plan_failure = plan_failure
            await self._write(record)
            log_event("checkpoint_saved", point=point)

    async def cleanup(self, commit: str):
        """Only after publication and its receipt have been acknowledged by the service."""
        async with self.database.session() as db:
            row = await get_memory_state(db, repository_id=self.repository_id, lock=True)
            if (not row or row.version != self.version or row.status != "ready"
                    or row.commit_sha != commit or row.base_ref != self.base_ref):
                return False
            current = await self._read()
            if (not current or current.version > self.version or current.target != commit
                    or current.base_ref != self.base_ref):
                return False
            await self.saver.adelete_thread(self.thread_id)
            return True
