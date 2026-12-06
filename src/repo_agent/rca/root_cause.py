"""Root-cause analysis under the evidence rule.

A cause is CONCLUSIVE only when the reasoner cites at least one ``file:line`` and
every citation exists in the snapshot. Anything else is INCONCLUSIVE, with the
reason recorded. The agent never states a cause it cannot point to.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from repo_agent.analysis.findings import Finding
from repo_agent.rca.classify import finding_key
from repo_agent.rca.evidence import Evidence, verify_evidence
from repo_agent.rca.reasoning import Claim, Reasoner


class RootCauseVerdict(StrEnum):
    CONCLUSIVE = "CONCLUSIVE"
    INCONCLUSIVE = "INCONCLUSIVE"


class RootCauseReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding: str
    verdict: RootCauseVerdict
    cause: str | None = None
    evidence: tuple[Evidence, ...] = ()
    reason: str


class EdgeCaseReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding: str
    verified: tuple[Claim, ...] = ()
    # Claims dropped because their evidence did not exist in the snapshot.
    rejected: int = 0


def investigate_root_cause(
    finding: Finding, root: Path, reasoner: Reasoner
) -> RootCauseReport:
    key = finding_key(finding)
    claim = reasoner.root_cause(finding)
    if claim is None:
        return _inconclusive(key, "no cause proposed")
    if not claim.evidence:
        return _inconclusive(key, "no evidence cited")
    if not verify_evidence(root, claim.evidence):
        return _inconclusive(key, "cited evidence does not exist in the repository")
    return RootCauseReport(
        finding=key,
        verdict=RootCauseVerdict.CONCLUSIVE,
        cause=claim.text,
        evidence=claim.evidence,
        reason="cause cites verified repository evidence",
    )


def investigate_edge_cases(
    finding: Finding, root: Path, reasoner: Reasoner
) -> EdgeCaseReport:
    """Keep only edge cases whose cited evidence exists; count the rest."""
    claims = reasoner.edge_cases(finding)
    verified = tuple(claim for claim in claims if verify_evidence(root, claim.evidence))
    return EdgeCaseReport(
        finding=finding_key(finding),
        verified=verified,
        rejected=len(claims) - len(verified),
    )


def _inconclusive(key: str, reason: str) -> RootCauseReport:
    return RootCauseReport(
        finding=key, verdict=RootCauseVerdict.INCONCLUSIVE, reason=reason
    )
