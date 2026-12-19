"""Redis Streams transport between the ASGI gateway and Agent workers."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import Any, TypeAlias

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class _Job:
    session_id: str
    run_id: str
    execution_id: str
    actor_id: int | None = None
    message_id: str = ""
    reclaimed: bool = False


@dataclass(frozen=True, kw_only=True)
class ChatJob(_Job):
    message: str
    clarification_id: str | None = None
    answers: list[dict[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class ResumeJob(_Job):
    interrupt_id: str
    decision: str


AgentJob: TypeAlias = ChatJob | ResumeJob


_PUBLISH_JOB = """
if redis.call('EXISTS', KEYS[3]) == 1 then return 1 end
if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
redis.call('XADD', KEYS[1], '*', 'job', ARGV[1])
redis.call('SET', KEYS[2], cjson.decode(ARGV[1]).execution_id, 'EX', ARGV[2])
redis.call('SET', KEYS[3], '1', 'EX', ARGV[2])
return 1
"""

_ACK_JOB = """
redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
if redis.call('GET', KEYS[2]) == ARGV[3] then
    redis.call('DEL', KEYS[2], KEYS[3])
end
"""


class RedisRunQueue:
    """At-least-once job delivery with a per-session queue marker.

    The marker prevents duplicate POSTs from creating two jobs before a worker
    starts. Redis pending entries are reclaimed after ``claim_idle_ms`` when a
    worker dies.
    """

    def __init__(
        self,
        client: Any,
        *,
        prefix: str,
        stream: str = "agent-jobs",
        group: str = "agent-workers",
        claim_idle_ms: int = 60_000,
        marker_ttl_seconds: int = 3600,
        active_ttl_seconds: int = 90,
    ) -> None:
        self._redis = client
        self._prefix = prefix
        self._stream = f"{prefix}{stream}"
        self._group = group
        self._claim_idle_ms = max(1_000, int(claim_idle_ms))
        self._marker_ttl = max(1, int(marker_ttl_seconds))
        self._active_ttl = max(10, int(active_ttl_seconds))
        self._group_ready = False

    def _queued_key(self, session_id: str) -> str:
        return f"{self._prefix}queued:{session_id}"

    def _active_key(self, session_id: str) -> str:
        return f"{self._prefix}active-job:{session_id}"

    async def prepare(self) -> None:
        """Ensure the consumer group exists before accepting worker jobs."""
        await self._ensure_group()

    async def _ensure_group(self) -> None:
        if self._group_ready:
            return
        try:
            await self._redis.xgroup_create(
                self._stream,
                self._group,
                id="0",
                mkstream=True,
            )
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._group_ready = True

    @staticmethod
    def _encode(job: AgentJob) -> str:
        payload = {
            "session_id": job.session_id, "run_id": job.run_id, "execution_id": job.execution_id,
            "actor_id": job.actor_id,
        }
        if isinstance(job, ChatJob):
            payload.update(
                kind="chat", message=job.message, clarification_id=job.clarification_id,
                answers=job.answers,
            )
        else:
            payload.update(kind="resume", interrupt_id=job.interrupt_id, decision=job.decision)
        return json.dumps(payload, ensure_ascii=False)

    async def publish(self, job: AgentJob) -> bool:
        """One atomic reservation + enqueue, including retries after a lost reply."""
        kind = "resume" if isinstance(job, ResumeJob) else "chat"
        return bool(await self._redis.eval(
            _PUBLISH_JOB, 3, self._stream, self._queued_key(job.session_id),
            f"{self._prefix}{kind}:{job.execution_id}", self._encode(job), self._marker_ttl,
        ))

    async def has_job(self, session_id: str) -> bool:
        return bool(await self._redis.exists(self._queued_key(session_id)))

    async def claim(
        self,
        *,
        consumer: str,
        block_ms: int = 2_000,
    ) -> AgentJob | None:
        await self._ensure_group()
        pending = await self._redis.xautoclaim(
            self._stream,
            self._group,
            consumer,
            self._claim_idle_ms,
            start_id="0-0",
            count=1,
        )
        messages = pending[1] if isinstance(pending, (list, tuple)) and len(pending) > 1 else []
        if messages:
            decoded = await self._decode(message_id=messages[0][0], fields=messages[0][1])
            if decoded is not None and await self._active(decoded.session_id):
                messages = []
            elif decoded is not None:
                await self.activate(decoded.session_id, consumer=consumer)
                return replace(decoded, reclaimed=True)
            else:
                return None
        if not messages:
            rows = await self._redis.xreadgroup(
                self._group,
                consumer,
                {self._stream: ">"},
                count=1,
                block=block_ms,
            )
            messages = rows[0][1] if rows else []
        if not messages:
            return None
        message_id, fields = messages[0]
        decoded = await self._decode(message_id=message_id, fields=fields)
        if decoded is not None:
            await self.activate(decoded.session_id, consumer=consumer)
        return decoded

    async def _decode(self, *, message_id: str | bytes, fields: dict) -> AgentJob | None:
        entry_id = message_id.decode() if isinstance(message_id, bytes) else message_id
        try:
            raw = fields.get(b"job") or fields.get("job")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or "choice" in payload:
                raise ValueError("Invalid agent job payload")
            fields = {key: payload[key] for key in ("session_id", "run_id", "execution_id")}
            if not all(isinstance(value, str) and value.strip() for value in fields.values()):
                raise ValueError("Agent job is missing a required ID")
            fields.update(message_id=entry_id, actor_id=payload.get("actor_id"))
            if payload["kind"] == "resume":
                return ResumeJob(**fields, interrupt_id=payload["interrupt_id"], decision=payload["decision"])
            if payload["kind"] != "chat" or not isinstance(payload["message"], str):
                raise ValueError("Invalid chat job")
            return ChatJob(
                **fields, message=payload["message"],
                clarification_id=payload.get("clarification_id"), answers=payload.get("answers"),
            )
        except (TypeError, ValueError, KeyError):
            logger.exception("无法解析 Agent job，直接确认丢弃：%s", entry_id)
            await self._redis.xack(self._stream, self._group, entry_id)
            return None

    async def activate(self, session_id: str, *, consumer: str) -> None:
        await self._redis.set(
            self._active_key(session_id),
            consumer,
            ex=self._active_ttl,
        )

    async def touch(self, session_id: str, *, consumer: str) -> None:
        await self.activate(session_id, consumer=consumer)

    async def _active(self, session_id: str) -> bool:
        return bool(await self._redis.exists(self._active_key(session_id)))

    async def ack(self, *, session_id: str, message_id: str, execution_id: str) -> None:
        await self._redis.eval(
            _ACK_JOB, 3, self._stream, self._queued_key(session_id), self._active_key(session_id),
            self._group, message_id, execution_id,
        )

    async def release_marker(self, session_id: str) -> None:
        await self._redis.delete(self._queued_key(session_id))

    async def remove_session(self, session_id: str) -> None:
        await self.release_marker(session_id)


__all__ = ["AgentJob", "ChatJob", "RedisRunQueue", "ResumeJob"]
