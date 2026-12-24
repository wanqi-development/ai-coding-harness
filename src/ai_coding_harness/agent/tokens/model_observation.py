"""Observe adapter calls before LangChain aggregates usage across chunks."""

from collections.abc import Mapping
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from langchain.agents.structured_output import ProviderStrategy
from langchain_anthropic import ChatAnthropic

from ai_coding_harness.agent.chat_model import ReasoningContentChatOpenAI
from ai_coding_harness.agent.reasoning_history import strip_reasoning_history

from .estimator import TokenEstimator
from .persistence import use_cached_profile
from .recorder import Attempt, logger
from .registry import registry_for
from .snapshots import freeze_request, input_fingerprint, token_route
from .types import TokenEstimate
from .usage import NormalizedUsage, normalize_usage

_attempt: ContextVar[Attempt | None] = ContextVar("token_attempt", default=None)


@contextmanager
def _observe_safely():
    try:
        yield
    except Exception:  # noqa: BLE001 - shadow observation must never retry the request
        # Exception messages from provider objects can contain request data.
        logger.warning("TOKEN_USAGE_SHADOW observation_failed")


def _message_usage(attempt: Attempt, message, info: Mapping) -> NormalizedUsage | None:
    metadata = message.response_metadata
    name = info.get("model_name") or metadata.get("model_name")
    if isinstance(name, str) and name:
        attempt.resolved_model = name
    usage = getattr(message, "usage_metadata", None)
    return normalize_usage(usage, "langchain") if isinstance(usage, Mapping) else None


def _observe_chunk(attempt: Attempt, chunk) -> None:
    if attempt.snapshot is None:
        return
    message = chunk.message
    info = chunk.generation_info or {}
    usage = _message_usage(attempt, message, info)
    endpoint = attempt.snapshot.endpoint_type
    metadata = message.response_metadata
    if endpoint == "chat_completions":
        if info.get("finish_reason") or metadata.get("finish_reason"):
            attempt.response_complete = True
        # Compatible endpoints report cumulative counts. Only take usage once
        # the model has signaled completion, including the trailing usage chunk.
        terminal = attempt.response_complete
    else:
        terminal = getattr(message, "chunk_position", None) == "last"
        if terminal:
            attempt.response_complete = metadata.get("status", "completed") == "completed"
    if usage is not None:
        attempt.stream.observe(usage, terminal=terminal)


class _TokenObservation:
    """Mixin for provider adapters. SDK internal retries are one observable attempt."""

    _token_provider = ""
    _token_estimator = TokenEstimator()

    def configure_token_estimator(
        self, provider: str, manifest: Path | None, encoding_dir: Path | None
    ) -> None:
        self._token_provider = provider
        self._token_estimator = TokenEstimator(registry_for(manifest, encoding_dir))

    def _token_endpoint(self, payload: dict) -> str:
        if isinstance(self, ChatAnthropic):
            return "anthropic"
        return "responses" if "input" in payload else "chat_completions"

    def token_request_preview(self, request):
        """Serialize a read-only preview. Agent skills and runtime tools run downstream."""
        with _observe_safely():
            kwargs = dict(request.model_settings)
            if isinstance(request.response_format, ProviderStrategy):
                kwargs.update(request.response_format.to_model_kwargs())
            if request.tools:
                kwargs = self.bind_tools(
                    request.tools, tool_choice=request.tool_choice, **kwargs
                ).kwargs
            messages = request.messages
            cleaned = strip_reasoning_history(
                messages, keep_deepseek=getattr(self, "replay_deepseek_reasoning", False)
            )
            if cleaned is not None:
                messages = cleaned
            if request.system_message is not None:
                messages = [request.system_message, *messages]
            # Preview serialization must never produce or replace a dispatch sample.
            token = _attempt.set(None)
            try:
                payload = self._get_request_payload(messages, **kwargs)
            finally:
                _attempt.reset(token)
            return token_route(self, payload, self._token_endpoint(payload)), payload
        return None

    def token_preview_observation(self, request) -> tuple[TokenEstimate, str] | None:
        with _observe_safely():
            if prepared := self.token_request_preview(request):
                route, payload = prepared
                return use_cached_profile(
                    self._token_estimator.estimate_request(route, payload)
                ), input_fingerprint(payload)
        return None

    def token_estimation_preview(self, request) -> TokenEstimate | None:
        observation = self.token_preview_observation(request)
        return observation[0] if observation else None

    def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict:
        payload = super()._get_request_payload(*args, **kwargs)
        if (attempt := _attempt.get()) is not None:
            with _observe_safely():
                attempt.snapshot = freeze_request(self, payload, self._token_endpoint(payload))
        return payload

    async def _agenerate(self, *args: Any, **kwargs: Any):
        attempt = Attempt(streaming=False)
        token = _attempt.set(attempt)
        try:
            result = await super()._agenerate(*args, **kwargs)
        except BaseException as error:
            with _observe_safely():
                attempt.finish(error=error)
            raise
        finally:
            _attempt.reset(token)
        with _observe_safely():
            if result.generations:
                message = result.generations[0].message
                usage = _message_usage(attempt, message, result.llm_output or {})
                attempt.response_complete = (
                    message.response_metadata.get("status", "completed") == "completed"
                )
                attempt.finish(usage)
            else:
                attempt.finish()
        return result

    async def _astream(self, *args: Any, **kwargs: Any):
        attempt = Attempt(streaming=True)
        try:
            async with aclosing(super()._astream(*args, **kwargs)) as stream:
                while True:
                    # Don't hold a ContextVar token across yield or async-generator
                    # finalization in a different task.
                    token = _attempt.set(attempt)
                    try:
                        chunk = await anext(stream)
                    except StopAsyncIteration:
                        break
                    finally:
                        _attempt.reset(token)
                    with _observe_safely():
                        _observe_chunk(attempt, chunk)
                    yield chunk
        except BaseException as error:
            with _observe_safely():
                attempt.finish(error=error)
            raise
        else:
            with _observe_safely():
                attempt.finish()


class ObservedChatOpenAI(_TokenObservation, ReasoningContentChatOpenAI):
    """OpenAI-compatible model with shadow usage observation."""


class ObservedChatAnthropic(_TokenObservation, ChatAnthropic):
    """Native Anthropic model with shadow usage observation."""
