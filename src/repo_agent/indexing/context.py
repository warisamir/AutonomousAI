"""RepositoryContext: everything the agent knows about a repository snapshot.

Built in one pass: the tree is walked once, and the walk feeds the inventory and
the Python index. The dependency graph is derived from the index. Nothing here
reads a file twice or runs repository code.

Retrieval order (Phase 3 plan): exact symbol lookup first, then the dependency
graph. Embedding search is not part of this module.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict

from repo_agent.indexing.dependencies import build_dependency_graph
from repo_agent.indexing.indexer import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_PARALLEL_THRESHOLD,
    index_python_files,
)
from repo_agent.indexing.inventory import FileInventory, build_inventory
from repo_agent.indexing.models import DependencyGraph, RepoIndex, Symbol
from repo_agent.indexing.walk import walk_repository


class SymbolMatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    symbol: Symbol


class RepositoryContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    index: RepoIndex
    graph: DependencyGraph
    inventory: FileInventory

    def find_symbol(self, name: str) -> tuple[SymbolMatch, ...]:
        """Every definition whose bare name equals ``name``, in path then line order.

        Matching is exact and case-sensitive. A dotted name such as ``Cls.method``
        is not split; the bare name of the definition is compared.
        """
        matches = [
            SymbolMatch(path=file.path, symbol=symbol)
            for file in self.index.files
            for symbol in file.symbols
            if symbol.name == name
        ]
        matches.sort(key=lambda match: (match.path, match.symbol.start_line))
        return tuple(matches)


def build_repository_context(
    root: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    workers: int | None = None,
    parallel_threshold: int = DEFAULT_PARALLEL_THRESHOLD,
) -> RepositoryContext:
    """Walk ``root`` once and assemble its context.

    Raises ``NotADirectoryError`` if ``root`` is not an existing directory.
    """
    root = root.resolve()
    if not root.is_dir():
        raise NotADirectoryError(str(root))

    walked = walk_repository(root)
    index = index_python_files(
        root.name,
        walked,
        max_file_bytes=max_file_bytes,
        workers=workers,
        parallel_threshold=parallel_threshold,
    )
    return RepositoryContext(
        index=index,
        graph=build_dependency_graph(index),
        inventory=build_inventory(walked),
    )
