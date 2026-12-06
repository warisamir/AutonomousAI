"""A unit of queued work: investigate one GitHub issue.

Identity is the thread id derived from the repository and issue number, so the
same issue can be queued once however many times it is labelled or redelivered.
"""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from repo_agent.domain.identifiers import THREAD_ID_PATTERN, parse_full_name

_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


class WorkStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"


class WorkItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    thread_id: str = Field(pattern=THREAD_ID_PATTERN)
    repository: str
    issue_number: int = Field(ge=1)

    @classmethod
    def for_issue(cls, repository: str, issue_number: int) -> WorkItem:
        parse_full_name(repository)  # rejects anything that could escape a URL path
        slug = _UNSAFE.sub("_", repository.lower())
        return cls(
            thread_id=f"issue-{slug}-{issue_number}"[:128],
            repository=repository,
            issue_number=issue_number,
        )
