"""Solution feasibility: a rule-based gate before any fix is attempted.

This decides only whether a fix is plausible without a human. It does not choose
or write a fix. The rules are deliberately conservative:

- an inconclusive root cause needs a human;
- an impact wider than ``MAX_FEASIBLE_IMPACT`` files, or one that was truncated,
  needs a human;
- otherwise the finding is FEASIBLE, meaning it may proceed to branch creation
  (which is gated again by the workflow's approval rules).
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from repo_agent.rca.impact import ImpactReport
from repo_agent.rca.root_cause import RootCauseReport, RootCauseVerdict

MAX_FEASIBLE_IMPACT = 10


class Feasibility(StrEnum):
    FEASIBLE = "FEASIBLE"
    NEEDS_HUMAN = "NEEDS_HUMAN"


class FeasibilityReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding: str
    verdict: Feasibility
    reasons: tuple[str, ...]


def assess_feasibility(
    root_cause: RootCauseReport, impact: ImpactReport
) -> FeasibilityReport:
    reasons: list[str] = []
    if root_cause.verdict is not RootCauseVerdict.CONCLUSIVE:
        reasons.append(f"root cause inconclusive: {root_cause.reason}")
    if not impact.supported:
        reasons.append("impact analysis is not available for this language")
    elif impact.truncated or impact.transitive_total > MAX_FEASIBLE_IMPACT:
        reasons.append(
            f"impact too wide: {impact.transitive_total} dependent files "
            f"(limit {MAX_FEASIBLE_IMPACT})"
        )
    verdict = Feasibility.NEEDS_HUMAN if reasons else Feasibility.FEASIBLE
    return FeasibilityReport(
        finding=root_cause.finding,
        verdict=verdict,
        reasons=tuple(reasons) or ("within automated limits",),
    )
