"""Keep command credential redaction local to one asynchronous execution."""

import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from ai_coding_harness.safety.redact import REDACTED, redact

_patterns: ContextVar[re.Pattern[str] | None] = ContextVar("command_credential_patterns", default=None)


@contextmanager
def redact_command_values(values: Iterable[str]) -> Iterator[None]:
    terms: set[str] = set()
    for value in values:
        if value:
            terms.update((value, value.replace("\r\n", "\n"), repr(value)[1:-1]))
            terms.update(json.dumps(value, ensure_ascii=ascii_only)[1:-1] for ascii_only in (True, False))
            # The SDK joins line events using LF, and a command may print a multiline value line by line.
            terms.update(line for line in value.splitlines() if line)
    pattern = re.compile("|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True))) if terms else None
    token = _patterns.set(pattern)
    try:
        yield
    finally:
        _patterns.reset(token)


def command_redaction_active() -> bool:
    return _patterns.get() is not None


def redact_command_text(text: str) -> str:
    pattern = _patterns.get()
    return redact(pattern.sub(REDACTED, text) if pattern is not None else text)
