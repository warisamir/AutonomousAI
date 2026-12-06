"""Evidence: a ``file:line`` citation that must exist in the repository snapshot.

Evidence is checked against the files on disk before any conclusion relies on it.
The check never follows symlinks, never leaves the repository root, and reads at
most ``MAX_EVIDENCE_BYTES``. Only the path and line are kept, never the source
text, so no repository content is copied into the checkpoint store.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

MAX_EVIDENCE_BYTES = 1024 * 1024


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str  # repo-relative, POSIX
    line: int = Field(ge=1)


def resolve_repo_file(root: Path, relative: str) -> Path | None:
    """Return the regular file at ``relative`` under ``root``, or ``None``.

    Refused: absolute paths, drive letters, backslashes, ``..`` components,
    any symlink along the path, and anything that is not a regular file.
    """
    if not relative or "\\" in relative or ":" in relative:
        return None
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        return None
    current = root
    for part in pure.parts:
        current = current / part
        if current.is_symlink():
            return None
    if not current.is_file():
        return None
    return current


def line_exists(root: Path, path: str, line: int) -> bool:
    """True if ``path`` is a readable repository file with at least ``line`` lines."""
    file = resolve_repo_file(root, path)
    if file is None:
        return False
    try:
        if file.stat().st_size > MAX_EVIDENCE_BYTES:
            return False
        with file.open("rb") as handle:
            line_count = sum(1 for _ in handle)
    except OSError:
        return False
    return 1 <= line <= line_count


def verify_evidence(root: Path, evidence: tuple[Evidence, ...]) -> bool:
    """True only if there is at least one citation and every citation exists."""
    return bool(evidence) and all(
        line_exists(root, item.path, item.line) for item in evidence
    )
