"""Numeric snapshots of serialized provider inputs used during shadow observation."""

import hashlib
import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter
from urllib.parse import urlsplit

from langchain_core.messages import HumanMessage

from .estimator import TokenEstimator, split_request
from .persistence import use_cached_profile
from .types import TokenEstimate, TokenRoute

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TokenRequestSnapshot:
    gateway_id: str
    endpoint_type: str
    requested_model: str
    raw_tokens: int
    calibrated_tokens: int
    calibration_ratio: float
    component_tokens: dict[str, int]
    skip_reason: str | None
    started_at: str
    counting_version: str = "serialized-context-approx-v1"
    estimate: TokenEstimate | None = None
    equivalent_models: tuple[str, ...] = ()
    fingerprint: str | None = None
    estimation_ms: float | None = None


def input_fingerprint(payload: Mapping) -> str:
    """Compare input contents in memory. The fingerprint is never logged or persisted."""
    keys = (
        "messages",
        "input",
        "system",
        "instructions",
        "tools",
        "tool_choice",
        "functions",
        "function_call",
        "response_format",
        "text",
        "output_config",
        "previous_response_id",
        "conversation",
        "extra_body",
        "container",
    )
    content = {key: payload[key] for key in keys if key in payload and payload[key] is not None}
    payload_bytes = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload_bytes).hexdigest()


def token_route(model, payload: Mapping, endpoint_type: str) -> TokenRoute:
    url = urlsplit(
        str(
            getattr(model, "openai_api_base", None)
            or getattr(model, "anthropic_api_url", None)
            or ""
        )
    )
    route = f"{url.scheme}://{url.hostname}:{url.port or ''}{url.path.rstrip('/')}"
    return TokenRoute(
        hashlib.sha256(route.encode()).hexdigest()[:24],
        endpoint_type,
        str(payload.get("model", "")),
        getattr(model, "_token_provider", ""),
    )


def freeze_request(model, payload: Mapping, endpoint_type: str) -> TokenRequestSnapshot:
    # Keep middleware imports out of the model construction import graph.
    from ai_coding_harness.agent.middleware.context_calibration import CALIBRATION, model_key
    from ai_coding_harness.agent.middleware.context_tokens import context_token_counter

    route = token_route(model, payload, endpoint_type)
    parts = split_request(payload, endpoint_type)
    estimator = getattr(model, "_token_estimator", None) or TokenEstimator()
    estimate = fingerprint = elapsed_ms = None
    equivalent_models = ()
    try:
        started = perf_counter()
        estimate = use_cached_profile(estimator.estimate_request(route, payload, parts=parts))
        elapsed_ms = (perf_counter() - started) * 1000
        equivalent_models = estimator.registry.equivalent_models(route)
        fingerprint = input_fingerprint(payload)
    except Exception:  # noqa: BLE001 - retain the original observation if the local estimate fails
        logger.warning("TOKEN_USAGE_SHADOW local_estimate_failed")
    tools = payload.get("tools") or []
    tools = tools if isinstance(tools, list) else [tools]
    legacy_parts = {
        "history": parts.history,
        "system": parts.system,
        "tools": tools,
        "schema": parts.schema,
    }
    components = {
        key: context_token_counter(
            [HumanMessage(content=json.dumps(value, ensure_ascii=False, separators=(",", ":")))]
        )
        if value
        else 0
        for key, value in legacy_parts.items()
    }
    raw = sum(components.values())
    ratio = CALIBRATION.ratio(model_key(model))
    return TokenRequestSnapshot(
        route.gateway_id,
        endpoint_type,
        route.requested_model,
        raw,
        math.ceil(raw * ratio),
        ratio,
        components,
        parts.skip_reason,
        datetime.now(UTC).isoformat(),
        estimate=estimate,
        equivalent_models=equivalent_models,
        fingerprint=fingerprint,
        estimation_ms=elapsed_ms,
    )
