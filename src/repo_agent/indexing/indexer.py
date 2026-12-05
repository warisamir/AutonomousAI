"""Repository indexer for Python source files.

Walks a repository, parses each ``.py`` file with the standard-library ``ast``
module, and records symbols (functions, async functions, classes) and imports.

Efficiency choices:
- Directory walk uses ``os.scandir`` and never follows symlinks, so it cannot
  escape the repository or loop.
- Excluded directories (VCS, virtualenvs, caches, build output) are pruned
  before descent.
- File size is checked with ``stat`` before the file is read.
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

from repo_agent.indexing.models import FileIndex, Import, RepoIndex, SkippedFile, Symbol

DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_PARALLEL_THRESHOLD = 200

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
    }
)

_Job = tuple[str, str]  # (absolute path, repo-relative POSIX path)


class _Collector(ast.NodeVisitor):
    """Collects symbols and imports in source order, tracking the enclosing scope."""

    def __init__(self) -> None:
        self.symbols: list[Symbol] = []
        self.imports: list[Import] = []
        self._scope: list[str] = []

    def _record_definition(self, node: ast.AST, name: str, kind: str) -> None:
        end = getattr(node, "end_lineno", None) or node.lineno  # type: ignore[attr-defined]
        self.symbols.append(
            Symbol(
                kind=kind,  # type: ignore[arg-type]
                name=name,
                parent=self._scope[-1] if self._scope else None,
                start_line=node.lineno,  # type: ignore[attr-defined]
                end_line=end,
            )
        )
        self._scope.append(name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._record_definition(node, node.name, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._record_definition(node, node.name, "async_function")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._record_definition(node, node.name, "class")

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


def _index_one(file_job: _Job, max_file_bytes: int) -> FileIndex | SkippedFile:
    """Index a single file. Top-level so it can be pickled for the process pool."""
    abs_path, rel_path = file_job
    try:
        size = os.stat(abs_path).st_size
    except OSError as exc:
        return SkippedFile(path=rel_path, reason=f"stat failed: {type(exc).__name__}")
    if size > max_file_bytes:
        return SkippedFile(path=rel_path, reason=f"larger than {max_file_bytes} bytes")
    try:
        source_bytes = Path(abs_path).read_bytes()
    except OSError as exc:
        return SkippedFile(path=rel_path, reason=f"read failed: {type(exc).__name__}")

    has_errors, symbols, imports = analyze_source(source_bytes)
    return FileIndex(
        path=rel_path,
        size_bytes=size,
        has_syntax_errors=has_errors,
        symbols=symbols,
        imports=imports,
    )


def discover_python_files(root: Path) -> list[_Job]:
    """List ``.py`` files under ``root`` as (absolute, relative) pairs, sorted."""
    jobs: list[_Job] = []
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in EXCLUDED_DIRS:
                        stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(
                    ".py"
                ):
                    relative_path = os.path.relpath(entry.path, root).replace(
                        os.sep, "/"
                    )
                    jobs.append((entry.path, relative_path))
    jobs.sort(key=lambda file_job: file_job[1])
    return jobs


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

    jobs = discover_python_files(root)
    results = _run_jobs(jobs, max_file_bytes, workers, parallel_threshold)

    files: list[FileIndex] = []
    skipped: list[SkippedFile] = []
    for result in results:
        if isinstance(result, FileIndex):
            files.append(result)
        else:
            skipped.append(result)

    return RepoIndex(root_name=root.name, files=tuple(files), skipped=tuple(skipped))


def _run_jobs(
    jobs: Sequence[_Job],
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
