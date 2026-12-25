"""Credential detection shared by chat ingress and LangChain agents."""

import re
from collections.abc import Callable

from langchain.agents.middleware import PIIMatch, PIIMiddleware

from ai_coding_harness.safety.redact import secret_terms

_CREDENTIAL_FORMAT = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"(?:gh[pousr]_|github_pat_|glpat-|xox[bp]-)[A-Za-z0-9_-]{20,}"
    r"|sk-[A-Za-z0-9_-]{24,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|LTAI[A-Za-z0-9]{12,}"
    r"|AIza[A-Za-z0-9_-]{35}"
    r")(?![A-Za-z0-9_-])"
)
CREDENTIAL_REDACTION = "[REDACTED_CREDENTIAL]"


def credential_detector(terms: tuple[str, ...] | Callable[[], tuple[str, ...]]) -> Callable[[str], list[PIIMatch]]:
    def detect(text: str) -> list[PIIMatch]:
        current = terms() if callable(terms) else terms
        active = [_CREDENTIAL_FORMAT]
        for term in dict.fromkeys(current):
            if term:
                active.append(re.compile(re.escape(term)))
        spans = sorted(match.span() for pattern in active for match in pattern.finditer(text))
        matches: list[PIIMatch] = []
        for start, end in spans:
            if matches and start < matches[-1]["end"]:
                match = matches[-1]
                match["end"] = max(match["end"], end)
                match["value"] = text[match["start"]:match["end"]]
            else:
                matches.append({"type": "credential", "start": start, "end": end, "value": text[start:end]})
        return matches

    return detect


def redact_credentials(text: str, detector: Callable[[str], list[PIIMatch]]) -> str:
    for match in reversed(detector(text)):
        text = text[:match["start"]] + CREDENTIAL_REDACTION + text[match["end"]:]
    return text


def credential_terms(settings, repo=None) -> tuple[str, ...]:
    return secret_terms(
        getattr(repo, "token", None),
        *settings.code_platform_secret_values(),
        *settings.model_secret_values(),
    )


def build_credential_middleware(terms: tuple[str, ...] | Callable[[], tuple[str, ...]]) -> PIIMiddleware:
    return PIIMiddleware(
        "credential", detector=credential_detector(terms), strategy="redact",
        apply_to_input=True, apply_to_tool_results=True,
    )
