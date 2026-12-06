"""Impact analysis: which files depend, directly or indirectly, on a changed file.

Deterministic. It walks the dependency graph built in Phase 3 backwards from the
flagged file, so it needs no LLM and runs no repository code. A file that imports
nothing and is imported by nothing has an empty impact.
"""

from __future__ import annotations

from collections import defaultdict, deque

from pydantic import BaseModel, ConfigDict

from repo_agent.indexing.models import DependencyGraph

# Reported importers are capped so a utility module cannot blow up a checkpoint.
MAX_REPORTED_IMPORTERS = 200
# The dependency graph is built from Python imports only.
GRAPH_SUFFIXES = (".py",)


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
