"""Single source of truth for identifier formats and URL policy.

Every module that accepts a thread ID, commit SHA, repository name, git ref,
or base URL validates it with these definitions. Keeping them in one place
means an input is accepted or rejected the same way everywhere.

Pure functions only: no I/O and no imports from adapters.
"""

from __future__ import annotations

import re

THREAD_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
COMMIT_SHA_PATTERN = r"^[0-9a-f]{40}$"
# Owner and repository segments as GitHub allows them, plus the leading-dot guard below.
REPO_SEGMENT_PATTERN = r"^[A-Za-z0-9_.-]{1,100}$"
# Branch and tag names. Leading character is restricted so names cannot look like flags.
GIT_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$"

_THREAD_ID_RE = re.compile(THREAD_ID_PATTERN)
_REPO_SEGMENT_RE = re.compile(REPO_SEGMENT_PATTERN)
_GIT_REF_RE = re.compile(GIT_REF_PATTERN)
_COMMIT_SHA_RE = re.compile(COMMIT_SHA_PATTERN)
_RESERVED_SEGMENTS = frozenset({".", ".."})


def is_valid_thread_id(value: str) -> bool:
    return _THREAD_ID_RE.match(value) is not None


def is_valid_commit_sha(value: str) -> bool:
    return _COMMIT_SHA_RE.match(value) is not None


def is_valid_git_ref(value: str) -> bool:
    """A branch or tag name. Rejects ``..`` anywhere, which git treats as a range."""
    return _GIT_REF_RE.match(value) is not None and ".." not in value


def parse_full_name(full_name: str) -> tuple[str, str]:
    """Split ``owner/name`` and reject anything that could escape a URL path."""
    owner, separator, repo = full_name.partition("/")
    valid = (
        bool(separator)
        and _REPO_SEGMENT_RE.match(owner) is not None
        and _REPO_SEGMENT_RE.match(repo) is not None
        and owner not in _RESERVED_SEGMENTS
        and repo not in _RESERVED_SEGMENTS
        and not repo.endswith(".git")
    )
    if not valid:
        raise ValueError(
            "repository must be 'owner/name' using letters, digits, '_', '.', '-'"
        )
    return owner, repo


def require_https_url(url: str) -> str:
    """Reject non-HTTPS URLs: tokens must never travel in cleartext."""
    if not url.startswith("https://"):
        raise ValueError("URL must use https")
    return url
