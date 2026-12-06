"""Ports for the two model roles in a fix: the author and the independent reviewer.

Both outputs are untrusted. The proposer returns raw diff text that must pass
``assess_patch`` before it is applied; the reviewer fails closed (anything it
returns that cannot be read counts as "not approved").
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict

from repo_agent.analysis.findings import Finding
from repo_agent.rca.evidence import Evidence


class FixRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding: Finding
    cause: str
    evidence: tuple[Evidence, ...] = ()
    # Why the previous attempt was rejected, so the next one can differ.
    feedback: str | None = None


class ReviewVerdict(BaseModel):
    model_config = ConfigDict(frozen=True)

    approved: bool
    concerns: tuple[str, ...] = ()


class FixProposer(Protocol):
    def propose(self, request: FixRequest) -> str | None:
        """A unified diff that fixes the finding and adds a test, or ``None``."""
        ...


class PatchReviewer(Protocol):
    def review(
        self, request: FixRequest, diff: str, test_summary: str
    ) -> ReviewVerdict:
        """Independent judgement of ``diff``. Must not be the proposer's own model."""
        ...
