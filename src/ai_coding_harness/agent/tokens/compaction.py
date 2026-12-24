"""Select a replay-approved counter for one compaction decision."""

import json
import logging
import math
from pathlib import Path

from langchain.agents.structured_output import ProviderStrategy

from .calibration import WINDOW_SIZE, CalibrationProfile, profile_key
from .estimator import RequestTokenCounter, split_request
from .persistence import current_calibration
from .replay import MIN_HOLDOUT, MIN_NEAR_LIMIT, REPORT_VERSION
from .types import TokenRoute

logger = logging.getLogger(__name__)


class CompactionEstimateUnavailable(Exception):
    """The prepared route cannot supply compatible counts for this request."""


def approved_routes(path: Path | None) -> frozenset[str]:
    if path is None:
        return frozenset()
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if (
            report["report_version"] != REPORT_VERSION
            or report["source"] != "real_worker"
            or report["conflicting_attempts"] != 0
        ):
            return frozenset()
        return frozenset(
            key
            for key in report["eligible_routes"]
            if (row := report["routes"].get(key)) is not None
            and not row["blocked_by"]
            and row["holdout"] >= MIN_HOLDOUT
            and row["near_limit"] >= MIN_NEAR_LIMIT
            and key == profile_key(tuple(row["identity"]))
        )
    except (OSError, TypeError, KeyError, ValueError, AttributeError):
        logger.warning("TOKEN_CALIBRATION invalid_activation_report")
        return frozenset()


class CompactionCounter:
    """The request, tokenizer, protocol and Profile stay local to one decision."""

    def __init__(
        self,
        request,
        route: TokenRoute,
        tokenizer: RequestTokenCounter,
        profile: CalibrationProfile,
        method: str,
    ) -> None:
        self.request = request
        self.route = route
        self.tokenizer = tokenizer
        self.profile = profile
        self.method = method
        self._ratio = profile.effective_ratio()
        self._counts = {}

    @staticmethod
    def _key(request, messages) -> tuple:
        return id(request.system_message), tuple(map(id, messages))

    def _count(self, components: dict[str, int]) -> tuple[int, int]:
        total = sum(components.values())
        fixed = min(total, sum(components[key] for key in ("system", "tools", "schema")))
        overhead = math.ceil(fixed * self._ratio)
        return math.ceil(total * self._ratio) - overhead, overhead

    def counts(self, request, messages) -> tuple[int, int]:
        key = self._key(request, messages)
        if key not in self._counts:
            try:
                preview = request.override(messages=messages)
                prepared = request.model.token_request_preview(preview)
                if not prepared or prepared[0] != self.route:
                    raise CompactionEstimateUnavailable()
                payload = prepared[1]
                parts = split_request(payload, self.route.endpoint_type)
                components, method = self.tokenizer.components(self.route, parts, payload)
                if parts.skip_reason or method != self.method:
                    raise CompactionEstimateUnavailable()
                self._counts[key] = self._count(components)
            except Exception:  # noqa: BLE001 - an incompatible slice returns the whole decision to legacy
                raise CompactionEstimateUnavailable() from None
        return self._counts[key]

    def history(self, messages) -> int:
        return self.counts(self.request, messages)[0] if messages else 0


def prepare_compaction_counter(request, active_routes: frozenset[str]) -> CompactionCounter | None:
    service = current_calibration.get()
    serialize = getattr(request.model, "token_request_preview", None)
    if not active_routes or service is None or serialize is None:
        return None
    if request.response_format is not None and not isinstance(
        request.response_format, ProviderStrategy
    ):
        return None
    try:
        if not (prepared := serialize(request)):
            return None
        route, payload = prepared
        estimator = request.model._token_estimator
        tokenizer = estimator.counter(route)
        parts = split_request(payload, route.endpoint_type)
        selection = tokenizer.selection
        if parts.skip_reason or selection.fallback_reason:
            return None
        # Reject routes before counting when neither supported method is approved.
        identity = (
            route.gateway_id,
            route.endpoint_type,
            selection.canonical_model,
            selection.tokenizer.id,
            selection.tokenizer.version,
        )
        candidate_methods = ("serialized-fragments-v1", "local-chat-template-v1")
        if not any(
            profile_key((*identity, method)) in active_routes for method in candidate_methods
        ):
            return None
        components, method = tokenizer.components(route, parts, payload)
        if (
            method == "serialized-fragments-v1"
            and selection.family in {"deepseek", "qwen"}
            and route.endpoint_type == "chat_completions"
        ):
            return None
        key = profile_key((*identity, method))
        if key not in active_routes:
            return None
        profile = service.profile(key, require_fresh=True)
        if profile is None or profile.sample_count < WINDOW_SIZE or profile.estimated_sum <= 0:
            return None
        counter = CompactionCounter(request, route, tokenizer, profile, method)
        counter._counts[counter._key(request, request.messages)] = counter._count(components)
        return counter
    except Exception:  # noqa: BLE001 - shadow and legacy model execution remain available
        logger.warning("TOKEN_CALIBRATION compaction_counter_unavailable")
        return None
