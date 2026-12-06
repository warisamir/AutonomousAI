"""Single directory walk shared by the file inventory and the Python indexer.

The walk visits each directory once, prunes excluded directories before
descending, never follows symlinks, and returns every regular file with its
size. Callers filter by type. Sharing one walk means the tree is read once,
not once per consumer.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        "node_modules",
        "build",
        "dist",
        "target",
        ".gradle",
        ".next",
        "vendor",
        ".idea",
    }
)


@dataclass(frozen=True)
class WalkedFile:
    """A regular file found by the walk. ``rel_path`` is repo-relative, POSIX style."""

    abs_path: str
    rel_path: str
    size_bytes: int


def walk_repository(root: Path) -> tuple[WalkedFile, ...]:
    """Return every regular file under ``root``, sorted by relative path.

    Files whose metadata cannot be read are left out. Symlinks, including
    symlinked directories, are never followed.
    """
    files: list[WalkedFile] = []
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in EXCLUDED_DIRS:
                        stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                files.append(
                    WalkedFile(
                        abs_path=entry.path,
                        rel_path=os.path.relpath(entry.path, root).replace(os.sep, "/"),
                        size_bytes=size,
                    )
                )
    files.sort(key=lambda walked: walked.rel_path)
    return tuple(files)
