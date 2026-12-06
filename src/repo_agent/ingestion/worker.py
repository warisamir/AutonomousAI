"""Process queued issues: fetch the issue, clone, investigate, record the outcome.

``process_next`` is the whole use case, with every collaborator passed in, so it
is tested without GitHub or a model. The CLI in ``__main__`` wires the real ones.

The issue title and body are untrusted text. They are redacted, whitespace
collapsed and capped, then used only as the *symptom*: data that is matched
against the code and quoted to the model inside tags, never obeyed.

A failure marks the item FAILED with the exception type only and leaves it
there. It is not retried automatically, because a retry can spend money again.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from repo_agent.domain.ports import WorkQueue
from repo_agent.domain.work import WorkItem
from repo_agent.github.client import IssueInfo
from repo_agent.security.secrets import redact

MAX_SYMPTOM_CHARS = 500

IssueFetcher = Callable[[str, int], IssueInfo]
Cloner = Callable[[WorkItem], Path]
Investigator = Callable[[WorkItem, Path, str], None]


@dataclass(frozen=True)
class WorkResult:
    item: WorkItem
    ok: bool
    error_type: str | None = None


def symptom_from_issue(issue: IssueInfo) -> str:
    text = f"{issue.title}. {issue.body or ''}"
    return " ".join(redact(text).split())[:MAX_SYMPTOM_CHARS]


def process_next(
    queue: WorkQueue,
    issues: IssueFetcher,
    clone: Cloner,
    investigate: Investigator,
) -> WorkResult | None:
    """Handle one queued issue. ``None`` when the queue is empty."""
    item = queue.claim_next()
    if item is None:
        return None
    try:
        issue = issues(item.repository, item.issue_number)
        if issue.state != "open":
            raise IssueClosedError
        root = clone(item)
        investigate(item, root, symptom_from_issue(issue))
    except Exception as error:  # noqa: BLE001 - recorded by type, never by message
        queue.finish(item.thread_id, type(error).__name__)
        return WorkResult(item, ok=False, error_type=type(error).__name__)
    queue.finish(item.thread_id)
    return WorkResult(item, ok=True)


class IssueClosedError(RuntimeError):
    """The issue is no longer open, so there is nothing to investigate."""
