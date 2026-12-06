"""What a validated fix leaves behind in the checkpoint store.

The repair stage writes a ``FixRecord`` as the VALIDATION_GATES payload. The
publish stage reads it back: it is the only thing that may authorise a push.
It holds metadata and short summaries only, never diffs or source text.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from repo_agent.domain.identifiers import COMMIT_SHA_PATTERN
from repo_agent.rca.evidence import Evidence


class FixRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    ready: bool
    finding: str
    cause: str = ""
    evidence: tuple[Evidence, ...] = ()
    branch: str | None = None
    commit: str | None = Field(default=None, pattern=COMMIT_SHA_PATTERN)
    base_sha: str | None = Field(default=None, pattern=COMMIT_SHA_PATTERN)
    files: tuple[str, ...] = ()
    tests_summary: str = ""
    review_concerns: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> FixRecord:
        return cls.model_validate(payload)
