"""Use pinned tiktoken vocabulary data without invoking its downloader."""

import base64
import os
import tempfile
from functools import lru_cache
from hashlib import sha1
from importlib.metadata import version
from pathlib import Path

from .local import LocalTokenizer, verified_read

# Vocabulary checksums and split patterns from tiktoken 0.14.0. See TIKTOKEN-LICENSE.
_VOCABULARIES = {
    "cl100k_base": (
        "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7",
        r"'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s",
    ),
    "o200k_base": (
        "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d",
        (
            r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?"
            r"|[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?"
            r"|\p{N}{1,3}| ?[^\s\p{L}\p{N}]+[\r\n/]*|\s*[\r\n]+|\s+(?!\S)|\s+"
        ),
    ),
}


def _cache_path(name: str) -> Path | None:
    cache = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR"))
    if cache == "":
        return None
    url = f"https://openaipublic.blob.core.windows.net/encodings/{name}.tiktoken"
    key = sha1(url.encode(), usedforsecurity=False).hexdigest()
    return Path(cache or Path(tempfile.gettempdir()) / "data-gym-cache") / key


@lru_cache(maxsize=8)
def load_encoding(name: str, directory: Path | None) -> LocalTokenizer:
    import tiktoken

    digest, pattern = _VOCABULARIES[name]
    path = directory / f"{name}.tiktoken" if directory else _cache_path(name)
    if path is None:
        raise FileNotFoundError(name)
    ranks = {
        base64.b64decode(token): int(rank)
        for token, rank in (
            line.split() for line in verified_read(path, digest).splitlines() if line
        )
    }
    encoding = tiktoken.Encoding(
        name=name,
        pat_str=pattern,
        mergeable_ranks=ranks,
        special_tokens={},
    )
    return LocalTokenizer(
        name,
        f"{version('tiktoken')}:{digest}",
        lambda text: len(encoding.encode_ordinary(text)),
    )
