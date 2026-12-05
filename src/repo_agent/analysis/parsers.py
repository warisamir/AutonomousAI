"""Parsers from each tool's machine-readable output to normalised findings.

Each parser is pure: text in, ``ParseResult`` out. It raises ``ParseError``
on any unexpected shape instead of guessing, so a tool that changes its output
format is reported as a failed run rather than as zero findings.

Severity mapping (documented because the tools disagree):
- ruff: every rule is reported as ``medium``. Ruff's JSON has no severity scale.
- bandit: HIGH, MEDIUM, LOW map to ``high``, ``medium``, ``low``.
- mypy: ``error`` maps to ``medium``; ``note`` maps to ``info``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repo_agent.analysis.findings import (
    Finding,
    Severity,
    Tool,
    cap_message,
    normalise_path,
)


class ParseError(ValueError):
    """A tool's output did not have the expected shape."""


@dataclass(frozen=True)
class ParseResult:
    findings: tuple[Finding, ...]
    # Findings whose path was outside the repository and were refused.
    dropped_out_of_tree: int = 0
    # Tool-reported notes, such as files the tool could not analyse.
    notes: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class _RawRow:
    """One tool row before normalisation. Paths are still as the tool printed them."""

    raw_path: str
    rule_id: str
    severity: Severity
    message: str
    line: int


def _as_dict(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ParseError(f"{what} is not an object")
    return value


def _as_line(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ParseError(f"{what} is not a positive integer")
    return value


def _as_text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ParseError(f"{what} is not a string")
    return value


def _normalise(
    rows: list[_RawRow], root: Path, tool: Tool, notes: tuple[str, ...] = ()
) -> ParseResult:
    """Normalise raw rows, dropping out-of-tree paths and counting them."""
    findings: list[Finding] = []
    dropped = 0
    for row in rows:
        path = normalise_path(row.raw_path, root)
        if path is None:
            dropped += 1
            continue
        findings.append(
            Finding(
                tool=tool,
                rule_id=row.rule_id[:64] or "unknown",
                severity=row.severity,
                path=path,
                line=row.line,
                message=cap_message(row.message),
            )
        )
    return ParseResult(
        findings=tuple(findings), dropped_out_of_tree=dropped, notes=notes
    )


# ----- ruff -------------------------------------------------------------------


def parse_ruff(text: str, root: Path) -> ParseResult:
    """Parse ``ruff check --output-format json`` output: a JSON array."""
    try:
        items = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ParseError("ruff output is not JSON") from exc
    if not isinstance(items, list):
        raise ParseError("ruff output is not an array")

    rows: list[_RawRow] = []
    for item in items:
        obj = _as_dict(item, "ruff finding")
        location = _as_dict(obj.get("location"), "ruff location")
        rows.append(
            _RawRow(
                raw_path=_as_text(obj.get("filename"), "ruff filename"),
                rule_id=_as_text(obj.get("code") or "unknown", "ruff code"),
                severity="medium",
                message=_as_text(obj.get("message"), "ruff message"),
                line=_as_line(location.get("row"), "ruff row"),
            )
        )
    return _normalise(rows, root, "ruff")


# ----- bandit -----------------------------------------------------------------

_BANDIT_SEVERITY: dict[str, Severity] = {
    "HIGH": "high",
    "MEDIUM": "medium",
    "LOW": "low",
}


def parse_bandit(text: str, root: Path) -> ParseResult:
    """Parse ``bandit -f json`` output: an object with ``results`` and ``errors``."""
    try:
        document = _as_dict(json.loads(text), "bandit output")
    except json.JSONDecodeError as exc:
        raise ParseError("bandit output is not JSON") from exc

    results = document.get("results")
    if not isinstance(results, list):
        raise ParseError("bandit results is not an array")
    errors = document.get("errors", [])
    if not isinstance(errors, list):
        raise ParseError("bandit errors is not an array")

    rows: list[_RawRow] = []
    for item in results:
        obj = _as_dict(item, "bandit finding")
        severity_text = _as_text(obj.get("issue_severity"), "bandit severity")
        rows.append(
            _RawRow(
                raw_path=_as_text(obj.get("filename"), "bandit filename"),
                rule_id=_as_text(obj.get("test_id"), "bandit test_id"),
                severity=_BANDIT_SEVERITY.get(severity_text.upper(), "low"),
                message=_as_text(obj.get("issue_text"), "bandit issue_text"),
                line=_as_line(obj.get("line_number"), "bandit line_number"),
            )
        )
    notes: tuple[str, ...] = ()
    if errors:
        notes = (f"bandit could not analyse {len(errors)} file(s)",)
    return _normalise(rows, root, "bandit", notes)


# ----- mypy -------------------------------------------------------------------

_MYPY_SEVERITY: dict[str, Severity] = {"error": "medium", "note": "info"}


def parse_mypy(text: str, root: Path) -> ParseResult:
    """Parse ``mypy --output json`` output: one JSON object per line."""
    rows: list[_RawRow] = []
    for line_text in text.splitlines():
        if not line_text.strip():
            continue
        try:
            obj = _as_dict(json.loads(line_text), "mypy line")
        except json.JSONDecodeError as exc:
            raise ParseError("mypy output line is not JSON") from exc
        code = obj.get("code")
        rows.append(
            _RawRow(
                raw_path=_as_text(obj.get("file"), "mypy file"),
                rule_id=_as_text(code, "mypy code") if code else "mypy",
                severity=_MYPY_SEVERITY.get(
                    _as_text(obj.get("severity"), "mypy severity"), "info"
                ),
                message=_as_text(obj.get("message"), "mypy message"),
                line=_as_line(obj.get("line"), "mypy line"),
            )
        )
    return _normalise(rows, root, "mypy")
