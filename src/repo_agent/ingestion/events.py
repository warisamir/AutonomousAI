"""Decide which GitHub webhook events become queued work. Pure, no I/O.

Opt-in on three counts, so a stranger cannot start paid work by opening an issue:

1. the repository must be on the configured allow-list (empty list: nothing);
2. the event must be ``issues`` with action ``labeled``;
3. the label added must be the configured trigger label. Only people with
   triage access can add labels, so the label is the human decision to proceed.

The payload is untrusted data. It has already passed signature verification,
but every field is still type-checked, and issue text is never read here: the
worker fetches the issue itself from the API.
"""

from __future__ import annotations

import json
from typing import Any

from repo_agent.domain.work import WorkItem

DEFAULT_TRIGGER_LABEL = "agent-investigate"


def parse_repository_list(raw: str) -> frozenset[str]:
    """``"a/b, C/d"`` -> lower-cased ``{"a/b", "c/d"}``; blanks ignored."""
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def work_from_event(
    event: str,
    body: bytes,
    allowed_repositories: frozenset[str],
    trigger_label: str = DEFAULT_TRIGGER_LABEL,
) -> WorkItem | None:
    if event != "issues" or not allowed_repositories:
        return None
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("action") != "labeled":
        return None

    label = _dig(payload, "label", "name")
    full_name = _dig(payload, "repository", "full_name")
    number = _dig(payload, "issue", "number")
    if not isinstance(label, str) or label != trigger_label:
        return None
    if not isinstance(full_name, str) or full_name.lower() not in allowed_repositories:
        return None
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return None
    if _dig(payload, "issue", "pull_request") is not None:
        return None  # a pull request, not an issue
    try:
        return WorkItem.for_issue(full_name, number)
    except ValueError:
        return None


def _dig(payload: dict[str, Any], *path: str) -> Any:
    current: Any = payload
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current
