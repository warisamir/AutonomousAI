"""Import dependency graph between the files of one repository index.

Pure function over a ``RepoIndex``: it reads no files and runs no code. Each
import is resolved to a file in the index when possible. Imports that do not
resolve are reported as external, by top-level package name.

Assumptions (stated so they can be checked):
- The import root is the repository root, or its ``src/`` folder when that
  folder exists. Other layouts resolve nothing and are reported as external.
- A package (``pkg/__init__.py``) wins over a module (``pkg.py``) with the same
  dotted name, matching how Python searches a directory.
"""

from __future__ import annotations

from repo_agent.indexing.models import (
    DependencyEdge,
    DependencyGraph,
    Import,
    RepoIndex,
)

SOURCE_ROOT_PREFIX = "src/"


def module_name_for(path: str) -> tuple[str, bool] | None:
    """Return ``(dotted module name, is_package)`` for a repo-relative ``.py`` path.

    The root-level ``__init__.py`` maps to the empty name. Returns ``None`` when
    the path cannot be an importable module (non-``.py`` file, or a directory
    name that is not a valid Python identifier).
    """
    relative = path.removeprefix(SOURCE_ROOT_PREFIX)
    if not relative.endswith(".py"):
        return None
    parts = relative[: -len(".py")].split("/")
    is_package = parts[-1] == "__init__"
    if is_package:
        parts = parts[:-1]
    if not parts:
        return ("", True) if is_package else None
    if not all(part.isidentifier() for part in parts):
        return None
    return ".".join(parts), is_package


def _longest_known_prefix(dotted: str, module_to_path: dict[str, str]) -> str | None:
    """Return the file for the longest prefix of ``dotted`` that is a known module."""
    parts = dotted.split(".")
    for length in range(len(parts), 0, -1):
        candidate = ".".join(parts[:length])
        if candidate in module_to_path:
            return module_to_path[candidate]
    return None


def _absolute_name_for_relative(
    raw_module: str, importer_name: str, importer_is_package: bool
) -> str | None:
    """Turn ``..pkg.mod`` seen in ``importer_name`` into an absolute dotted name."""
    level = len(raw_module) - len(raw_module.lstrip("."))
    remainder = raw_module[level:]

    # The package that contains the importing file.
    containing_parts = importer_name.split(".") if importer_name else []
    if not importer_is_package:
        containing_parts = containing_parts[:-1]

    levels_up = level - 1
    if levels_up > len(containing_parts):
        return None  # relative import climbs above the repository root
    base_parts = containing_parts[: len(containing_parts) - levels_up]
    absolute_parts = base_parts + ([remainder] if remainder else [])
    absolute = ".".join(absolute_parts)
    return absolute or None


def _edges_for_import(
    imported: Import,
    file_path: str,
    importer: tuple[str, bool] | None,
    module_to_path: dict[str, str],
) -> tuple[list[DependencyEdge], str | None]:
    """Return the edges for one import, plus its external top-level name (if any)."""
    is_relative = imported.module.startswith(".")
    if is_relative:
        if importer is None:
            return [], None
        absolute = _absolute_name_for_relative(imported.module, *importer)
        if absolute is None:
            return [], None
    else:
        absolute = imported.module

    edges: list[DependencyEdge] = []
    base_target = _longest_known_prefix(absolute, module_to_path)
    if base_target is not None and base_target != file_path:
        edges.append(
            DependencyEdge(
                source=file_path,
                target=base_target,
                module=imported.module,
                line=imported.line,
            )
        )
    # "from pkg import helper" may name a submodule; it is an edge only if it exists.
    for name in imported.names:
        submodule_target = module_to_path.get(
            f"{absolute}.{name}" if absolute else name
        )
        if submodule_target is not None and submodule_target != file_path:
            # "from . import util" has module "." already; avoid writing "..util".
            label = (
                f"{imported.module}{name}"
                if imported.module.endswith(".")
                else f"{imported.module}.{name}"
            )
            edges.append(
                DependencyEdge(
                    source=file_path,
                    target=submodule_target,
                    module=label,
                    line=imported.line,
                )
            )

    external = None
    if base_target is None and not is_relative:
        external = absolute.split(".")[0]
    return edges, external


def build_dependency_graph(index: RepoIndex) -> DependencyGraph:
    """Resolve every import in ``index`` to a repository file where possible."""
    module_to_path: dict[str, str] = {}
    importer_info: dict[str, tuple[str, bool] | None] = {}
    for file_index in index.files:
        info = module_name_for(file_index.path)
        importer_info[file_index.path] = info
        if info is None or info[0] == "":
            continue
        name, is_package = info
        # On a duplicate name, a package takes precedence over a module.
        if name not in module_to_path or is_package:
            module_to_path[name] = file_index.path

    edges: list[DependencyEdge] = []
    externals: set[str] = set()
    for file_index in index.files:
        for imported in file_index.imports:
            file_edges, external = _edges_for_import(
                imported,
                file_index.path,
                importer_info[file_index.path],
                module_to_path,
            )
            edges.extend(file_edges)
            if external is not None:
                externals.add(external)

    edges.sort(key=lambda edge: (edge.source, edge.line, edge.target, edge.module))
    return DependencyGraph(
        edges=tuple(edges), external_modules=tuple(sorted(externals))
    )
