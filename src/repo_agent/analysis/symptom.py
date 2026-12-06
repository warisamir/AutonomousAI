"""Turn a reported problem (plain text) into code locations to investigate.

This is the language-independent way in: "latency budgets are never enforced" or
"login returns 500 for new users" is matched against file paths and lines using
word overlap, with camelCase and snake_case split into words. It is deterministic
and free. The best-matching lines become ``symptom`` findings that the normal
root-cause stage then investigates, so the evidence rule still applies: a cause
is only conclusive if every ``file:line`` it cites exists.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from repo_agent.analysis.findings import Finding
from repo_agent.analysis.heuristics import (
    MAX_FILE_BYTES,
    MAX_LINE_CHARS,
    SOURCE_LANGUAGES,
)
from repo_agent.indexing.inventory import language_for
from repo_agent.indexing.walk import walk_repository

MAX_SYMPTOM_CHARS = 500
MAX_LOCATIONS = 3
TEST_PATH_FACTOR = 0.5  # tests mention the same words but are rarely where the fault is
_DECLARATION = re.compile(r"^\s*(import|package|using|from|#include|use|require)\b")
MIN_WORD = 4
_WORDS = re.compile(r"[A-Za-z][a-z]+|[A-Z]+(?![a-z])|\d+")
_STOP = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "have",
        "been",
        "when",
        "then",
        "than",
        "they",
        "them",
        "their",
        "there",
        "what",
        "which",
        "while",
        "would",
        "could",
        "should",
        "into",
        "over",
        "under",
        "after",
        "before",
        "about",
        "does",
        "done",
        "doing",
        "not",
        "are",
        "the",
        "for",
        "and",
        "but",
        "our",
        "out",
        "any",
        "all",
        "can",
        "has",
        "had",
        "was",
        "were",
        "will",
    }
)


def words_of(text: str) -> list[str]:
    return [
        word.lower()
        for word in _WORDS.findall(text)
        if len(word) >= MIN_WORD and word.lower() not in _STOP
    ]


def locate_symptom(
    root: Path, symptom: str, limit: int = MAX_LOCATIONS
) -> list[Finding]:
    """Findings anchored at the lines that best match ``symptom`` (possibly none)."""
    wanted = Counter(words_of(symptom))
    if not wanted:
        return []
    message = " ".join(symptom.split())[:MAX_SYMPTOM_CHARS]
    scored: list[tuple[float, str, int]] = []
    for walked in walk_repository(root):
        if language_for(walked.rel_path) not in SOURCE_LANGUAGES:
            continue
        if walked.size_bytes > MAX_FILE_BYTES:
            continue
        try:
            text = Path(walked.abs_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        path_hits = len(wanted.keys() & set(words_of(walked.rel_path)))
        best_line, best_hits = 0, 0
        file_hits: set[str] = set()
        for number, line in enumerate(text.splitlines(), start=1):
            if len(line) > MAX_LINE_CHARS or _DECLARATION.match(line):
                continue
            hits = wanted.keys() & set(words_of(line))
            file_hits |= hits
            if len(hits) > best_hits:
                best_line, best_hits = number, len(hits)
        if best_line == 0 and path_hits == 0:
            continue
        # Reward distinct matching words across the whole file, then the best line.
        score = path_hits * 2 + len(file_hits) + best_hits * 1.5
        if _is_test_path(walked.rel_path):
            score *= TEST_PATH_FACTOR
        scored.append((score, walked.rel_path, best_line or 1))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        Finding(
            tool="symptom",
            rule_id="reported-problem",
            severity="high",
            path=path,
            line=line,
            message=message,
        )
        for _, path, line in scored[:limit]
    ]


def _is_test_path(path: str) -> bool:
    lowered = path.lower()
    return any(
        part in ("test", "tests", "__tests__", "spec") for part in lowered.split("/")
    ) or (
        lowered.rsplit("/", 1)[-1].startswith("test")
        or "test." in lowered
        or "spec." in lowered
    )
