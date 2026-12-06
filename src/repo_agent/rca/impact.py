"""Impact analysis: which files depend, directly or indirectly, on a changed file.

Deterministic. It walks the dependency graph built in Phase 3 backwards from the
flagged file, so it needs no LLM and runs no repository code. A file that imports
nothing and is imported by nothing has an empty impact.
"""

from __future__ import annotations

from collections import defaultdict, deque
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict

from repo_agent.indexing.models import DependencyGraph
from repo_agent.rca.context import CodeSearch

# Reported importers are capped so a utility module cannot blow up a checkpoint.
MAX_REPORTED_IMPORTERS = 200
# The dependency graph is built from Python imports only.
GRAPH_SUFFIXES = (".py",)
MIN_REFERENCE_NAME = 5


class ImpactReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    direct: tuple[str, ...]
    transitive_total: int
    transitive: tuple[str, ...]
    truncated: bool
    # False when the dependency graph does not cover this file's language, in
    # which case "no dependents" means "unknown", not "none".
    supported: bool = True
    # "import-graph" is exact for Python. "reference-scan" lists files whose text
    # mentions the flagged file's main type name: a useful but approximate guide
    # for other languages (it misses reflection and renamed imports).
    method: str = "import-graph"


def impact_of(graph: DependencyGraph, path: str) -> ImpactReport:
    importers: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        importers[edge.target].add(edge.source)

    direct = importers.get(path, set()) - {path}
    reached: set[str] = set(direct)
    queue: deque[str] = deque(direct)
    while queue:
        current = queue.popleft()
        for source in importers.get(current, set()):
            if source != path and source not in reached:
                reached.add(source)
                queue.append(source)

    ordered = sorted(reached)
    return ImpactReport(
        path=path,
        direct=tuple(sorted(direct)),
        transitive_total=len(ordered),
        transitive=tuple(ordered[:MAX_REPORTED_IMPORTERS]),
        truncated=len(ordered) > MAX_REPORTED_IMPORTERS,
        supported=path.endswith(GRAPH_SUFFIXES),
    )


def impact_by_reference(search: CodeSearch, path: str) -> ImpactReport:
    """Approximate impact for any language: files that mention this file's main type.

    The type name is taken from the file name (``Engine.java`` -> ``Engine``).
    When it is too short or generic to search for, impact stays "unknown".
    """
    name = PurePosixPath(path).stem
    if len(name) < MIN_REFERENCE_NAME:
        return impact_of(DependencyGraph(edges=(), external_modules=()), path)
    mentioning = search.files_mentioning(name, exclude=path)
    # A name found in most of the repository is not evidence of dependence.
    if len(mentioning) > max(10, search.file_count // 2):
        return impact_of(DependencyGraph(edges=(), external_modules=()), path)
    return ImpactReport(
        path=path,
        direct=tuple(mentioning[:MAX_REPORTED_IMPORTERS]),
        transitive_total=len(mentioning),
        transitive=tuple(mentioning[:MAX_REPORTED_IMPORTERS]),
        truncated=len(mentioning) > MAX_REPORTED_IMPORTERS,
        supported=True,
        method="reference-scan",
    )
