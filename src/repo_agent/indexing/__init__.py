"""Repository indexing (pure Python)."""

from repo_agent.indexing.context import (
    RepositoryContext,
    SymbolMatch,
    build_repository_context,
)
from repo_agent.indexing.indexer import analyze_source, index_repository
from repo_agent.indexing.inventory import FileInventory, InventoryEntry
from repo_agent.indexing.models import FileIndex, Import, RepoIndex, SkippedFile, Symbol

__all__ = [
    "FileIndex",
    "FileInventory",
    "Import",
    "InventoryEntry",
    "RepoIndex",
    "RepositoryContext",
    "SkippedFile",
    "Symbol",
    "SymbolMatch",
    "analyze_source",
    "build_repository_context",
    "index_repository",
]
