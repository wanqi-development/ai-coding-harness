"""Resolve offline tokenizers independently from the API protocol."""

import math
import re
import tomllib
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path

from .tokenizers.local import LocalTokenizer, load_asset
from .tokenizers.openai import load_encoding
from .types import TokenRoute

_CJK = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
_FAMILIES = {
    "openai": ("gpt", "chatgpt", "o1", "o3", "o4"),
    "gemini": ("gemini",),
    "deepseek": ("deepseek",),
    "kimi": ("kimi", "moonshot"),
    "qwen": ("qwen",),
    "anthropic": ("claude",),
}
_PROVIDER_FAMILY = {
    "openai": "openai",
    "gpt": "openai",
    "google": "gemini",
    "gemini": "gemini",
    "deepseek": "deepseek",
    "kimi": "kimi",
    "moonshot": "kimi",
    "qwen": "qwen",
    "dashscope": "qwen",
    "anthropic": "anthropic",
}


def _characters(text: str) -> int:
    cjk = sum(1 for _ in _CJK.finditer(text))
    return math.ceil(cjk / 1.6 + (len(text) - cjk) / 3.8)


_CHARACTER_TOKENIZER = LocalTokenizer("mixed_characters", "1", _characters)


@dataclass(frozen=True, slots=True)
class TokenizerSelection:
    tokenizer: LocalTokenizer
    family: str
    canonical_model: str
    fallback_reason: str | None = None


class TokenizerRegistry:
    """Exact manifest matches select local assets. Aliases require a gateway ID."""

    def __init__(self, manifest: Path | None = None, encoding_dir: Path | None = None):
        self.manifest = manifest
        self.encoding_dir = encoding_dir
        self._select_cached = lru_cache(maxsize=256)(self._select)
        self._asset_cached = lru_cache(maxsize=32)(self._load_manifest_asset)

    @cached_property
    def _manifest(self) -> dict:
        if self.manifest:
            try:
                return tomllib.loads(self.manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {}

    def _manifest_model(self, gateway: str, requested: str) -> str | None:
        models = self._manifest.get("models", {})
        if not isinstance(models, dict):
            return None
        matches = []
        for model, entry in models.items():
            family = entry.get("family") if isinstance(entry, dict) else None
            if not isinstance(family, str) or family not in _FAMILIES:
                continue
            scope = entry.get("gateway_id")
            if scope and gateway != scope:
                continue
            if requested == model:
                return model
            aliases = entry.get("aliases")
            if scope and isinstance(aliases, list) and requested in aliases:
                matches.append(model)
        return matches[0] if len(matches) == 1 else None

    def identity(self, route: TokenRoute) -> tuple[str, str]:
        requested = route.requested_model
        if model := self._manifest_model(route.gateway_id, requested):
            return model, self._manifest["models"][model]["family"]
        prefix = requested.lower().rsplit("/", 1)[-1]
        for name, prefixes in _FAMILIES.items():
            if prefix.startswith(prefixes):
                return requested, name
        return requested, _PROVIDER_FAMILY.get(route.provider.lower(), "unknown")

    def equivalent_models(self, route: TokenRoute) -> tuple[str, ...]:
        if not (model := self._manifest_model(route.gateway_id, route.requested_model)):
            return (route.requested_model,)
        entry = self._manifest["models"][model]
        aliases = entry.get("aliases", [])
        verified = (
            tuple(
                alias
                for alias in aliases
                if isinstance(alias, str) and self._manifest_model(route.gateway_id, alias) == model
            )
            if entry.get("gateway_id") and isinstance(aliases, list)
            else ()
        )
        return (model, *verified)

    def _load_manifest_asset(self, model: str) -> LocalTokenizer | None:
        if self.manifest is None:
            return None
        try:
            entry = self._manifest["models"][model]
            directory = self.manifest.parent
            template = None
            if entry.get("template"):
                template = (directory / entry["template"], entry["template_sha256"])
            return load_asset(
                directory / entry["file"], entry["sha256"], entry["revision"], template
            )
        except (
            ImportError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            AttributeError,
        ):
            return None
        except Exception:  # noqa: BLE001 - native tokenizers and template loaders use engine-specific errors
            return None

    def select(self, route: TokenRoute) -> TokenizerSelection:
        return self._select_cached(route)

    def _select(self, route: TokenRoute) -> TokenizerSelection:
        model, family = self.identity(route)
        if family == "openai":
            try:
                from tiktoken import encoding_name_for_model

                encoding = encoding_name_for_model(model)
            except (ImportError, KeyError):
                reason = "unmapped_openai_model"
            else:
                try:
                    return TokenizerSelection(
                        load_encoding(encoding, self.encoding_dir), family, model
                    )
                except (ImportError, KeyError, OSError, RuntimeError, ValueError):
                    reason = "local_asset_unavailable"
        elif family in {"gemini", "deepseek", "qwen"}:
            if self._manifest_model(route.gateway_id, route.requested_model) == model and (
                tokenizer := self._asset_cached(model)
            ):
                return TokenizerSelection(tokenizer, family, model)
            reason = "local_asset_unavailable"
        elif family == "kimi":
            reason = "kimi_generic_estimate"
        else:
            reason = "unsupported_model"
        return self.fallback(family, model, reason)

    def fallback(self, family: str, model: str, reason: str) -> TokenizerSelection:
        try:
            tokenizer = load_encoding("o200k_base", self.encoding_dir)
        except (ImportError, OSError, RuntimeError, ValueError):
            return TokenizerSelection(
                _CHARACTER_TOKENIZER, family, model, f"{reason}:o200k_unavailable"
            )
        return TokenizerSelection(tokenizer, family, model, reason)

    @staticmethod
    def characters(family: str, model: str) -> TokenizerSelection:
        return TokenizerSelection(_CHARACTER_TOKENIZER, family, model, "tokenizer_error")


@lru_cache(maxsize=8)
def registry_for(
    manifest: Path | None = None, encoding_dir: Path | None = None
) -> TokenizerRegistry:
    return TokenizerRegistry(manifest, encoding_dir)
