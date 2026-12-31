"""Transient model errors shared by retries and circuit-breaker accounting."""

from __future__ import annotations

import anthropic
import httpx
import openai
from langchain.agents.middleware import ModelRetryMiddleware
from langchain_core.exceptions import ModelError

try:
    import httpx2  # Anthropic SDK versions using the HTTPX fork.
except ImportError:
    httpx2 = None

_CONNECTION_ERRORS = (
    TimeoutError,
    ConnectionError,
    openai.APIConnectionError,
    anthropic.APIConnectionError,
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
if httpx2 is not None:
    _CONNECTION_ERRORS += (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError)


def is_retryable_model_error(exc: Exception) -> bool:
    if isinstance(exc, ModelError):
        return exc.is_retryable
    if isinstance(exc, _CONNECTION_ERRORS):
        return True
    if isinstance(exc, (openai.APIStatusError, anthropic.APIStatusError)):
        return exc.status_code in (408, 429) or 500 <= exc.status_code < 600
    return False


def model_retry_policy() -> ModelRetryMiddleware:
    """One retry policy for agent calls and repository memory requests."""
    return ModelRetryMiddleware(
        max_retries=3, retry_on=is_retryable_model_error, on_failure="error",
    )
