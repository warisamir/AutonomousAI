"""Output models for the repository index.

Frozen Pydantic models: an index is a snapshot and must not be mutated after
it is built. Paths are always relative to the repository root, using forward
slashes, so an index is portable across machines and never leaks local
absolute paths.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Version 2 added Import.names and the dependency graph models.
INDEX_SCHEMA_VERSION: Literal[2] = 2

SymbolKind = Literal["function", "async_function", "class"]


class Symbol(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: SymbolKind
    name: str
    # Name of the enclosing class or function, if any.
    parent: str | None = None
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class Import(BaseModel):
    model_config = ConfigDict(frozen=True)

    # For "from .pkg import x" this is ".pkg"; for "import os.path" it is "os.path".
    module: str
    line: int = Field(ge=1)
    # Names bound by "from ... import a, b" (empty for plain imports; "*" excluded).
    names: tuple[str, ...] = ()


class DependencyEdge(BaseModel):
    """One import in ``source`` that resolves to a file inside the repository."""

    model_config = ConfigDict(frozen=True)

    source: str
    target: str
    module: str
    line: int = Field(ge=1)


class DependencyGraph(BaseModel):
    model_config = ConfigDict(frozen=True)

    edges: tuple[DependencyEdge, ...] = ()
    # Top-level names of imports that do not resolve inside the repository.
    external_modules: tuple[str, ...] = ()


class FileIndex(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    size_bytes: int = Field(ge=0)
    has_syntax_errors: bool = False
    symbols: tuple[Symbol, ...] = ()
    imports: tuple[Import, ...] = ()


class SkippedFile(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    reason: str


class RepoIndex(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: Literal[2] = INDEX_SCHEMA_VERSION
    root_name: str
    files: tuple[FileIndex, ...] = ()
    skipped: tuple[SkippedFile, ...] = ()

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def symbol_count(self) -> int:
        return sum(len(file_index.symbols) for file_index in self.files)
