"""The reasoning port: where an LLM (or any other reasoner) plugs in.

No provider is chosen in Phase 4, so the default reasoner proposes nothing. With
it, every root cause is INCONCLUSIVE, which is the honest result. A real reasoner
is a later adapter of this port. Its output is untrusted: it is capped, its
evidence is verified, and it is never executed.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from repo_agent.analysis.findings import Finding
from repo_agent.rca.evidence import Evidence

MAX_CLAIM_CHARS = 1000


class Claim(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str = Field(min_length=1, max_length=MAX_CLAIM_CHARS)
    evidence: tuple[Evidence, ...] = ()


class Reasoner(Protocol):
    def root_cause(self, finding: Finding) -> Claim | None:
        """A proposed cause for ``finding``, or ``None`` if there is none."""
        ...

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        """Edge cases that could break a fix for ``finding``."""
        ...


class NullReasoner:
    """Proposes nothing. The default until a provider adapter is configured."""

    def root_cause(self, finding: Finding) -> Claim | None:
        return None

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        return ()
