"""Output models for the repository index.

Frozen Pydantic models: an index is a snapshot and must not be mutated after
it is built. Paths are always relative to the repository root, using forward
slashes, so an index is portable across machines and never leaks local
absolute paths.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

INDEX_SCHEMA_VERSION: Literal[1] = 1


class Symbol(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["function", "async_function", "class"]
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

    schema_version: Literal[1] = INDEX_SCHEMA_VERSION
    root_name: str
    files: tuple[FileIndex, ...] = ()
    skipped: tuple[SkippedFile, ...] = ()

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def symbol_count(self) -> int:
        return sum(len(file_index.symbols) for file_index in self.files)
