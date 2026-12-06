"""File inventory: every file in the repository, tagged by language where known.

The inventory is built from the walk alone. It does not read file contents, so
it is cheap even for large repositories. Language is inferred from the file
name only. A file with an unknown extension is still listed, with ``language``
set to ``None``.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from repo_agent.indexing.walk import WalkedFile

# Extension to language. Only the languages the agent can reason about are listed.
_LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".swift": "swift",
    ".sql": "sql",
    ".md": "markdown",
    ".toml": "toml",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
}


class InventoryEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    size_bytes: int = Field(ge=0)
    language: str | None = None


class FileInventory(BaseModel):
    model_config = ConfigDict(frozen=True)

    entries: tuple[InventoryEntry, ...]

    def count_by_language(self) -> dict[str, int]:
        """Number of files per language. Files with no known language count as ``unknown``."""
        counts: dict[str, int] = {}
        for entry in self.entries:
            key = entry.language or "unknown"
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))


def language_for(rel_path: str) -> str | None:
    """Return the language for a file name, or ``None`` if the suffix is not recognised."""
    return _LANGUAGE_BY_SUFFIX.get(PurePosixPath(rel_path).suffix.lower())


def build_inventory(files: Iterable[WalkedFile]) -> FileInventory:
    return FileInventory(
        entries=tuple(
            InventoryEntry(
                path=walked.rel_path,
                size_bytes=walked.size_bytes,
                language=language_for(walked.rel_path),
            )
            for walked in files
        )
    )
