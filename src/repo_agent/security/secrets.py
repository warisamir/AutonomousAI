"""Detect and redact credentials in text.

Used in three places: the commit-time scanner (scripts/check_secrets.py), the
log filter, and (later) any text sent to an LLM provider. Findings report the
kind and position only; the matched value is never returned or logged.

Patterns are deliberately specific (known token prefixes plus a minimum length)
so ordinary code and prose do not trip them. A miss is possible for an unknown
token format, so this is one layer, not the only one: secrets also stay out of
the repo through ``.gitignore``, ``.dockerignore`` and the allow-listed
subprocess environment.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

# (kind, pattern). Order matters only for which kind a span is reported as.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic-api-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-style-api-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("github-fine-grained-token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}")),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    (
        "private-key-block",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
            r"(?:.*?-----END [A-Z ]*PRIVATE KEY-----)?",
            re.DOTALL,
        ),
    ),
)


@dataclass(frozen=True)
class SecretHit:
    kind: str
    start: int
    end: int


def find_secrets(text: str) -> list[SecretHit]:
    """Return non-overlapping hits, ordered by position. Never includes the value."""
    hits: list[SecretHit] = []
    for kind, pattern in _PATTERNS:
        hits.extend(
            SecretHit(kind, match.start(), match.end())
            for match in pattern.finditer(text)
        )
    hits.sort(key=lambda hit: (hit.start, -hit.end))
    merged: list[SecretHit] = []
    for hit in hits:
        if merged and hit.start < merged[-1].end:
            continue
        merged.append(hit)
    return merged


def redact(text: str) -> str:
    """Replace every detected secret with ``[REDACTED:<kind>]``."""
    hits = find_secrets(text)
    if not hits:
        return text
    pieces: list[str] = []
    cursor = 0
    for hit in hits:
        pieces.append(text[cursor : hit.start])
        pieces.append(f"[REDACTED:{hit.kind}]")
        cursor = hit.end
    pieces.append(text[cursor:])
    return "".join(pieces)


_installed = False


def install_log_redaction() -> None:
    """Redact secrets from every log record's message, process-wide, once.

    Wraps the log record factory so it covers all loggers and handlers,
    including uvicorn's. Traceback text is formatted later and is not covered:
    keep secrets out of exception messages (Settings hides validation input).
    """
    global _installed
    if _installed:
        return
    _installed = True
    previous = logging.getLogRecordFactory()

    def factory(*args: object, **kwargs: object) -> logging.LogRecord:
        record = previous(*args, **kwargs)  # type: ignore[arg-type]
        message = record.getMessage()
        cleaned = redact(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return record

    logging.setLogRecordFactory(factory)
