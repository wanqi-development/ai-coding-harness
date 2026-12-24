"""Read verified tokenizer artifacts from disk without using hub loaders."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class LocalTokenizer:
    id: str
    version: str
    count: Callable[[str], int]
    render_chat: Callable[..., str] | None = None


def verified_read(path: Path, digest: str) -> bytes:
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest.lower():
        raise ValueError("Tokenizer artifact checksum mismatch")
    return data


def load_asset(
    path: Path, digest: str, revision: str, template: tuple[Path, str] | None
) -> LocalTokenizer:
    data = verified_read(path, digest)
    if path.suffix == ".model":
        from sentencepiece import SentencePieceProcessor

        tokenizer = SentencePieceProcessor(model_proto=data)
        engine = "sentencepiece"

        def count(text: str) -> int:
            return len(tokenizer.encode(text))
    elif path.suffix == ".json":
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_str(data.decode("utf-8"))
        tokenizer.no_padding()
        tokenizer.no_truncation()
        engine = "tokenizers"

        def count(text: str) -> int:
            return len(tokenizer.encode(text, add_special_tokens=False).ids)
    else:
        raise ValueError("Unsupported tokenizer artifact format")

    render_chat = None
    asset_version = f"{revision}:{digest.lower()}:{version(engine)}"
    if template:
        from jinja2 import StrictUndefined
        from jinja2.sandbox import ImmutableSandboxedEnvironment

        env = ImmutableSandboxedEnvironment(
            undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True
        )
        env.policies["json.dumps_kwargs"] = {"ensure_ascii": False, "sort_keys": False}
        chat = env.from_string(verified_read(*template).decode("utf-8"))

        def render_chat(**kwargs: Any) -> str:
            return chat.render(**kwargs)

        asset_version += f":{template[1].lower()}:{version('jinja2')}"
    return LocalTokenizer(engine, asset_version, count, render_chat)
