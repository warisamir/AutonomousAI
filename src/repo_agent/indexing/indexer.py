"""Repository indexer for Python source files.

Walks a repository, parses each ``.py`` file with the standard-library ``ast``
module, and records symbols (functions, async functions, classes) and imports.

Efficiency choices:
- The directory walk lives in ``walk.py``. It never follows symlinks and prunes
  excluded directories before descent. Its file sizes are reused here, so each
  file is stat-ed once.
- File size is checked before the file is read.
- Parsing runs in a process pool for large repositories. Below the threshold
  the pool's start-up cost outweighs the gain, so it runs sequentially.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

from repo_agent.indexing.models import (
    FileIndex,
    Import,
    RepoIndex,
    SkippedFile,
    Symbol,
    SymbolKind,
)
from repo_agent.indexing.walk import WalkedFile, walk_repository

DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_PARALLEL_THRESHOLD = 200

_DefinitionNode = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


class _Collector(ast.NodeVisitor):
    """Collects symbols and imports in source order, tracking the enclosing scope."""

    def __init__(self) -> None:
        self.symbols: list[Symbol] = []
        self.imports: list[Import] = []
        self._scope: list[str] = []

    def _record_definition(self, node: _DefinitionNode, kind: SymbolKind) -> None:
        self.symbols.append(
            Symbol(
                kind=kind,
                name=node.name,
                parent=self._scope[-1] if self._scope else None,
                start_line=node.lineno,
                # end_lineno is always set by the parser for parsed source.
                end_line=node.end_lineno or node.lineno,
            )
        )
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._record_definition(node, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._record_definition(node, "async_function")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._record_definition(node, "class")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append(Import(module=alias.name, line=node.lineno))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = "." * (node.level or 0) + (node.module or "")
        names = tuple(alias.name for alias in node.names if alias.name != "*")
        self.imports.append(Import(module=module, line=node.lineno, names=names))


def analyze_source(
    source: bytes,
) -> tuple[bool, tuple[Symbol, ...], tuple[Import, ...]]:
    """Return ``(has_syntax_errors, symbols, imports)`` for one module.

    Accepts bytes so Python's own encoding-declaration handling applies. A file
    that cannot be parsed is reported with ``has_syntax_errors=True`` and no
    symbols, rather than being silently dropped.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return True, (), ()
    collector = _Collector()
    collector.visit(tree)
    return False, tuple(collector.symbols), tuple(collector.imports)


def _index_one(walked: WalkedFile, max_file_bytes: int) -> FileIndex | SkippedFile:
    """Index a single file. Top-level so it can be pickled for the process pool."""
    rel_path = walked.rel_path
    if walked.size_bytes > max_file_bytes:
        return SkippedFile(path=rel_path, reason=f"larger than {max_file_bytes} bytes")
    try:
        source_bytes = Path(walked.abs_path).read_bytes()
    except OSError as exc:
        return SkippedFile(path=rel_path, reason=f"read failed: {type(exc).__name__}")

    has_errors, symbols, imports = analyze_source(source_bytes)
    return FileIndex(
        path=rel_path,
        size_bytes=walked.size_bytes,
        has_syntax_errors=has_errors,
        symbols=symbols,
        imports=imports,
    )


def index_python_files(
    root_name: str,
    walked_files: Sequence[WalkedFile],
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    workers: int | None = None,
    parallel_threshold: int = DEFAULT_PARALLEL_THRESHOLD,
) -> RepoIndex:
    """Index the ``.py`` files among ``walked_files``. Other files are ignored.

    Takes the output of :func:`walk_repository`, so a caller that also needs the
    inventory walks the tree only once.
    """
    python_files = [
        walked for walked in walked_files if walked.rel_path.endswith(".py")
    ]
    results = _run_jobs(python_files, max_file_bytes, workers, parallel_threshold)

    files: list[FileIndex] = []
    skipped: list[SkippedFile] = []
    for result in results:
        if isinstance(result, FileIndex):
            files.append(result)
        else:
            skipped.append(result)

    return RepoIndex(root_name=root_name, files=tuple(files), skipped=tuple(skipped))


def index_repository(
    root: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    workers: int | None = None,
    parallel_threshold: int = DEFAULT_PARALLEL_THRESHOLD,
) -> RepoIndex:
    """Build a :class:`RepoIndex` for the repository at ``root``.

    Raises ``NotADirectoryError`` if ``root`` is not an existing directory.
    """
    root = root.resolve()
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    return index_python_files(
        root.name,
        walk_repository(root),
        max_file_bytes=max_file_bytes,
        workers=workers,
        parallel_threshold=parallel_threshold,
    )


def _run_jobs(
    jobs: Sequence[WalkedFile],
    max_file_bytes: int,
    workers: int | None,
    parallel_threshold: int,
) -> list[FileIndex | SkippedFile]:
    worker_count = workers if workers is not None else min(os.cpu_count() or 1, 8)
    worker_fn = partial(_index_one, max_file_bytes=max_file_bytes)

    if worker_count <= 1 or len(jobs) < parallel_threshold:
        return [worker_fn(file_job) for file_job in jobs]

    chunksize = max(1, len(jobs) // (worker_count * 4))
    with ProcessPoolExecutor(max_workers=worker_count) as pool:
        return list(pool.map(worker_fn, jobs, chunksize=chunksize))
