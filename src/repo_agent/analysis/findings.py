"""Normalised finding model shared by every static-analysis tool.

A finding is data about the repository, not an instruction. Tool messages can
quote untrusted source text, so messages are length-capped and never
interpreted here.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Tool = Literal["ruff", "bandit", "mypy", "heuristic", "symptom"]
Severity = Literal["high", "medium", "low", "info"]

MAX_MESSAGE_CHARS = 500


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    tool: Tool
    rule_id: str = Field(max_length=64)
    severity: Severity
    path: str  # repo-relative, POSIX, never absolute or containing ".."
    line: int = Field(ge=1)
    message: str = Field(max_length=MAX_MESSAGE_CHARS)


def cap_message(text: str) -> str:
    """Trim a tool message to the cap, marking the cut."""
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - 1] + "…"


def normalise_path(raw: str, root: Path) -> str | None:
    """Return the repo-relative POSIX path, or ``None`` if it points outside ``root``.

    Accepts relative paths (as bandit and mypy print them, relative to the
    working directory) and absolute paths (as ruff prints them). Anything that
    resolves outside the root, or contains ``..``, is refused.
    """
    text = raw.replace("\\", "/")
    if _is_absolute(text):
        try:
            text = Path(raw).resolve().relative_to(root).as_posix()
        except ValueError:
            return None
    parts = [part for part in PurePosixPath(text).parts if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _is_absolute(posix_text: str) -> bool:
    return PurePosixPath(posix_text).is_absolute() or (
        len(posix_text) > 1 and posix_text[1] == ":"
    )
