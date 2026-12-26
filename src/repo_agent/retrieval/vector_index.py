"""Vector search over a repository's source code.

Each source file is cut into overlapping chunks, every chunk is embedded, and a
question in plain language is answered with the chunks whose vectors are closest
to it (cosine similarity). This finds code that shares *meaning* with the query,
where ``CodeSearch.related`` finds code that shares *identifiers*.

The index lives in memory and is rebuilt per run. Embedding is fast enough that
a stored index would only add a way to be stale. Search is exact: a repository
has at most ``MAX_CHUNKS`` chunks, one matrix product, so an approximate index
would trade accuracy for nothing.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from repo_agent.rca.context import MAX_WINDOW_CHARS, CodeSearch, CodeWindow
from repo_agent.retrieval.embedder import Embedder, Vectors

CHUNK_LINES = 40
CHUNK_STRIDE = 30  # consecutive chunks share 10 lines, so no function is only cut
MAX_CHUNKS = 20_000


@dataclass(frozen=True)
class _Chunk:
    path: str
    first: int
    last: int

    def overlaps(self, other: _Chunk) -> bool:
        return (
            self.path == other.path
            and self.first <= other.last
            and other.first <= self.last
        )


def _unit_rows(vectors: Vectors) -> Vectors:
    """Scale rows to length 1, so a dot product is a cosine. Zero rows stay zero."""
    lengths = np.linalg.norm(vectors, axis=1, keepdims=True)
    scaled: Vectors = (vectors / np.where(lengths == 0, 1, lengths)).astype(np.float32)
    return scaled


class VectorIndex:
    """Built once per repository, read-only afterwards."""

    def __init__(self, code: CodeSearch, embedder: Embedder) -> None:
        self._code = code
        self._embedder = embedder
        self._chunks: list[_Chunk] = []
        texts: list[str] = []
        for path, lines in code.files():
            # The last ``overlap`` lines are always inside the previous chunk.
            overlap = CHUNK_LINES - CHUNK_STRIDE
            for start in range(0, max(1, len(lines) - overlap), CHUNK_STRIDE):
                body = "\n".join(lines[start : start + CHUNK_LINES])
                if not body.strip() or len(self._chunks) >= MAX_CHUNKS:
                    continue
                last = min(start + CHUNK_LINES, len(lines))
                self._chunks.append(_Chunk(path, start + 1, last))
                texts.append(f"{path}\n{body}")  # the path itself carries meaning
        self._vectors = _unit_rows(embedder.embed(texts)) if texts else None

    @property
    def chunk_count(self) -> int:
        return len(self._chunks)

    def search(self, query: str, limit: int) -> list[CodeWindow]:
        """The ``limit`` closest chunks, best first, never two that overlap."""
        if self._vectors is None or not query.strip():
            return []
        question = _unit_rows(self._embedder.embed([query]))[0]
        scores = self._vectors @ question
        picked: list[_Chunk] = []
        windows: list[CodeWindow] = []
        for position in np.argsort(-scores, kind="stable"):
            if len(windows) >= limit or scores[position] <= 0:
                break
            chunk = self._chunks[position]
            if any(chunk.overlaps(other) for other in picked):
                continue
            window = self._code.span(
                chunk.path, chunk.first, chunk.last, MAX_WINDOW_CHARS
            )
            if window is not None:
                picked.append(chunk)
                windows.append(window)
        return windows
