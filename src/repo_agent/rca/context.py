"""Code context for root-cause analysis: the flagged code plus what it connects to.

A bug is rarely explained by one window. This module builds, deterministically
and for free, the set of code windows a reasoner should read:

1. the primary window around the finding (wide for a reported problem);
2. windows from other files that share *rare* identifiers with it: the callee
   that is never called, the publisher whose event nobody consumes.

It works on any source language: files are indexed as text, identifiers are
tokenised with one regex, and a file is ranked by how many of the query
identifiers it contains, weighting rare ones heavily (an identifier that
appears in most files says nothing) and files that *define* one even more.
No repository code is executed and no model is called.

Everything is bounded: files read, bytes indexed, windows returned, characters
per window and in total. Each window records exactly which lines it shows, so a
caller can insist that evidence cites only lines that were actually presented.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from repo_agent.analysis.heuristics import MAX_FILE_BYTES, SOURCE_LANGUAGES
from repo_agent.indexing.inventory import language_for
from repo_agent.indexing.walk import walk_repository
from repo_agent.rca.evidence import Evidence

MAX_INDEXED_FILES = 5000
MAX_INDEXED_BYTES = 30 * 1024 * 1024
MAX_QUERY_IDENTIFIERS = 60
MAX_RELATED_FILES = 5
RELATED_RADIUS = 25
MAX_WINDOW_CHARS = 3500
MAX_TOTAL_CHARS = 24_000
COMMON_FILE_FRACTION = 0.15  # identifiers in more of the repo than this are noise
MIN_IDENTIFIER = 4
DEFINITION_BONUS = 3.0

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
_DEFINITION = re.compile(
    r"\b(?:class|interface|enum|record|struct|trait|object|def|function|func|fn|type)"
    r"\s+([A-Za-z_][A-Za-z0-9_]{3,})"
)
_KEY_BLOCK = re.compile(r"-----(BEGIN|END) [A-Z ]*PRIVATE KEY-----")
MASKED_LINE = "[REDACTED:private-key]"


@dataclass(frozen=True)
class CodeWindow:
    path: str
    first: int
    last: int
    text: str  # numbered lines: "<n>: <source>"

    def shows(self, evidence: Evidence) -> bool:
        return evidence.path == self.path and self.first <= evidence.line <= self.last


def identifiers_in(text: str) -> list[str]:
    """Distinct identifiers in order of first appearance."""
    return list(dict.fromkeys(_IDENTIFIER.findall(text)))


def mask_key_blocks(lines: list[str]) -> list[str]:
    """Replace every line of a private-key block, keeping line numbers intact.

    ``redact`` recognises a block by its first line, so a window that opens in
    the middle of one would show the key. Masking whole files closes that gap.
    """
    masked = list(lines)
    start: int | None = None
    for number, line in enumerate(lines):
        for marker in _KEY_BLOCK.finditer(line):
            if marker.group(1) == "BEGIN":
                start = number
            elif start is not None:
                masked[start : number + 1] = [MASKED_LINE] * (number + 1 - start)
                start = None
    return masked


class CodeSearch:
    """Text index of a repository's source files. Built once, read-only."""

    def __init__(self, root: Path) -> None:
        self._lines: dict[str, list[str]] = {}
        self._postings: dict[str, dict[str, list[int]]] = defaultdict(dict)
        self._definitions: dict[str, set[str]] = defaultdict(set)
        total = 0
        for walked in walk_repository(root):
            if len(self._lines) >= MAX_INDEXED_FILES or total >= MAX_INDEXED_BYTES:
                break
            if language_for(walked.rel_path) not in SOURCE_LANGUAGES:
                continue
            if walked.size_bytes > MAX_FILE_BYTES:
                continue
            try:
                text = Path(walked.abs_path).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
            total += walked.size_bytes
            lines = mask_key_blocks(text.splitlines())
            self._lines[walked.rel_path] = lines
            for number, line in enumerate(lines, start=1):
                for identifier in set(_IDENTIFIER.findall(line)):
                    self._postings[identifier].setdefault(walked.rel_path, []).append(
                        number
                    )
                for match in _DEFINITION.finditer(line):
                    self._definitions[match.group(1)].add(walked.rel_path)

    @property
    def file_count(self) -> int:
        return len(self._lines)

    def has_file(self, path: str) -> bool:
        return path in self._lines

    def files(self) -> Iterator[tuple[str, Sequence[str]]]:
        """Every indexed file as ``(path, lines)``, in path order."""
        yield from self._lines.items()

    def window(
        self, path: str, centre: int, radius: int, max_chars: int
    ) -> CodeWindow | None:
        return self.span(path, max(1, centre - radius), centre + radius, max_chars)

    def span(
        self, path: str, first: int, last: int, max_chars: int
    ) -> CodeWindow | None:
        """Lines ``first``..``last`` of an indexed file, or ``None`` if there are none."""
        lines = self._lines.get(path)
        if lines is None or first < 1:
            return None
        last = min(len(lines), last)
        if last < first:
            return None
        text = "\n".join(f"{n}: {lines[n - 1]}" for n in range(first, last + 1))
        if len(text) > max_chars:
            text = text[:max_chars]
            last = first + text.count("\n")
        return CodeWindow(path=path, first=first, last=last, text=text)

    def files_mentioning(
        self, identifier: str, exclude: str | None = None
    ) -> list[str]:
        """Source files whose text contains ``identifier`` (a plain-text reference scan)."""
        return sorted(p for p in self._postings.get(identifier, {}) if p != exclude)

    def related(
        self, primary_path: str, identifiers: list[str], limit: int = MAX_RELATED_FILES
    ) -> list[CodeWindow]:
        """Windows from other files that share rare identifiers with the primary code."""
        ceiling = max(3, int(COMMON_FILE_FRACTION * max(self.file_count, 1)))
        scores: defaultdict[str, float] = defaultdict(float)
        line_hits: dict[str, Counter[int]] = defaultdict(Counter)
        for identifier in identifiers[:MAX_QUERY_IDENTIFIERS]:
            posting = self._postings.get(identifier)
            if not posting or len(posting) > ceiling:
                continue
            weight = 1.0 / math.log2(2 + len(posting))
            for path, numbers in posting.items():
                if path == primary_path:
                    continue
                scores[path] += weight * (1 + 0.2 * min(len(numbers), 5))
                if path in self._definitions.get(identifier, ()):
                    scores[path] += DEFINITION_BONUS * weight
                for number in numbers:
                    line_hits[path][number] += 1
        windows: list[CodeWindow] = []
        for path, _ in sorted(scores.items(), key=lambda item: (-item[1], item[0]))[
            :limit
        ]:
            best = max(line_hits[path].items(), key=lambda item: (item[1], -item[0]))[0]
            window = self.window(path, best, RELATED_RADIUS, MAX_WINDOW_CHARS)
            if window is not None:
                windows.append(window)
        return windows


def fit_budget(
    windows: list[CodeWindow], max_chars: int = MAX_TOTAL_CHARS
) -> list[CodeWindow]:
    """Keep windows in priority order until the character budget is spent."""
    kept: list[CodeWindow] = []
    spent = 0
    for window in windows:
        if spent + len(window.text) > max_chars:
            continue
        kept.append(window)
        spent += len(window.text)
    return kept
