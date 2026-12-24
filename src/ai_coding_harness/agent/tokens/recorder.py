"""Pair shadow snapshots and usage within the lifetime of a model call."""

import asyncio
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from langchain_core.exceptions import ContextOverflowError

from .calibration import MIN_SAMPLE_TOKENS, CalibrationSample, profile_key
from .persistence import current_calibration
from .snapshots import TokenRequestSnapshot
from .usage import NormalizedUsage, StreamUsage

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LogicalCall:
    id: str
    kind: str
    preflight: dict | None = None
    fingerprint: str | None = None


_call: ContextVar[LogicalCall | None] = ContextVar("token_logical_call", default=None)


@contextmanager
def logical_call(kind: str):
    token = _call.set(LogicalCall(uuid4().hex, kind))
    try:
        yield
    finally:
        _call.reset(token)


def record_preflight(
    snapshot: dict,
    *,
    compacted: bool,
    request=None,
    input_limit: int | None = None,
    emergency_threshold: float | None = None,
) -> None:
    if call := _call.get():
        call.preflight = {
            "history_tokens": snapshot["history_tokens"],
            "history_budget": snapshot["budget"],
            "compacted": compacted,
            "input_limit": input_limit,
            "counter": snapshot.get("counter", "legacy"),
            "emergency_threshold": emergency_threshold,
        }
        call.fingerprint = None
        preview = getattr(request.model, "token_preview_observation", None) if request else None
        try:
            if preview is not None and (observation := preview(request)):
                estimate, call.fingerprint = observation
                call.preflight["estimate"] = asdict(estimate)
        except Exception:  # noqa: BLE001 - preview cannot change model execution
            logger.warning("TOKEN_USAGE_SHADOW preflight_unavailable")


class Attempt:
    def __init__(self, *, streaming: bool) -> None:
        self.call = _call.get() or LogicalCall(uuid4().hex, "direct")
        self.preflight = self.call.preflight
        self.preflight_fingerprint = self.call.fingerprint
        self.id = uuid4().hex
        self.snapshot: TokenRequestSnapshot | None = None
        self.streaming = streaming
        self.stream = StreamUsage()
        self.resolved_model: str | None = None
        self.response_complete = False
        self.finished = False

    def finish(
        self, usage: NormalizedUsage | None = None, *, error: BaseException | None = None
    ) -> None:
        if self.finished or self.snapshot is None:
            return
        self.finished = True
        completed_at = datetime.now(UTC)
        if self.streaming:
            usage = self.stream.final
        reason = self.snapshot.skip_reason
        if error is not None:
            reason = (
                "cancelled"
                if isinstance(error, (asyncio.CancelledError, GeneratorExit))
                else "failed"
            )
        elif usage is None or not usage.input_tokens:
            reason = reason or "missing_usage"
        elif not self.response_complete:
            reason = reason or "incomplete_response"
        elif usage.server_tool_prompt_tokens:
            reason = reason or "server_tool_usage"
        elif self.resolved_model and self.resolved_model not in (
            self.snapshot.equivalent_models or (self.snapshot.requested_model,)
        ):
            reason = reason or "unverified_model"
        sample = {
            **asdict(self.snapshot),
            "logical_call_id": self.call.id,
            "call_kind": self.call.kind,
            "attempt_id": self.id,
            "attempt_boundary": "model_adapter",
            "preflight": self.preflight,
            "preflight_matches": bool(
                self.preflight_fingerprint
                and self.preflight_fingerprint == self.snapshot.fingerprint
                and self.snapshot.estimate is not None
                and self.preflight is not None
                and self.preflight["estimate"]["calibration_key"]
                == self.snapshot.estimate.calibration_key
            ),
            "compaction_counter": self.preflight.get("counter", "legacy")
            if self.preflight
            else "legacy",
            "provider_overflow": isinstance(error, ContextOverflowError),
            "resolved_model": self.resolved_model,
            "streaming": self.streaming,
            "usage": asdict(usage) if usage else None,
            "usage_chunks": self.stream.chunks,
            "chunk_input_sum": self.stream.input_sum if self.stream.chunks else None,
            "completed_at": completed_at.isoformat(),
            "eligible": reason is None,
            "skip_reason": reason,
        }
        sample.pop("fingerprint")
        if (estimate := self.snapshot.estimate) is not None:
            learning_reason = reason
            if estimate.coverage != "complete":
                learning_reason = learning_reason or "partial_estimate"
            elif not self.snapshot.requested_model:
                learning_reason = learning_reason or "unverified_model"
            elif estimate.raw_tokens < MIN_SAMPLE_TOKENS:
                learning_reason = learning_reason or "below_sample_threshold"
            sample["calibration_eligible"] = learning_reason is None
            sample["calibration_skip_reason"] = learning_reason
            if service := current_calibration.get():
                service.submit(
                    CalibrationSample(
                        attempt_id=UUID(self.id),
                        logical_call_id=UUID(self.call.id),
                        calibration_key=profile_key(estimate.calibration_key),
                        route_identity=estimate.calibration_key,
                        requested_model=self.snapshot.requested_model,
                        resolved_model=self.resolved_model,
                        started_at=datetime.fromisoformat(self.snapshot.started_at),
                        completed_at=completed_at,
                        legacy_raw_tokens=self.snapshot.raw_tokens,
                        legacy_calibrated_tokens=self.snapshot.calibrated_tokens,
                        estimated_tokens=estimate.raw_tokens,
                        calibrated_tokens=estimate.calibrated_tokens,
                        conservative_tokens=estimate.conservative_tokens,
                        profile_version=estimate.profile_version,
                        ratio=estimate.ratio,
                        margin=estimate.margin,
                        actual_tokens=usage.input_tokens if usage else None,
                        output_tokens=usage.output_tokens if usage else None,
                        cached_input_tokens=usage.cached_input_tokens if usage else None,
                        usage_source=usage.source if usage else None,
                        eligible=learning_reason is None,
                        skip_reason=learning_reason,
                    )
                )
        logger.info("TOKEN_USAGE_SHADOW %s", json.dumps(sample, ensure_ascii=False))
