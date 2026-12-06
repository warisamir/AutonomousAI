"""Classify a validated finding. Pure rules, no I/O.

Classes (plan, Phase 4):

- ``PROBABLE``: a likely defect that is worth root-cause analysis.
- ``POTENTIAL``: a heuristic warning (for example most Bandit output) that needs
  a human to judge before anyone acts on it.
- ``QUALITY``: style or maintainability only; not a defect.
- ``HUMAN``: the finding no longer matches the snapshot, so it needs a person.

``CONFIRMED`` is deliberately absent. It requires a reproduction, which needs the
sandbox (Phase 5). No rule here can produce it.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from repo_agent.analysis.findings import Finding
from repo_agent.rca.evidence import line_exists


class FindingClass(StrEnum):
    PROBABLE = "PROBABLE"
    POTENTIAL = "POTENTIAL"
    QUALITY = "QUALITY"
    HUMAN = "HUMAN"


# Pyflakes codes that flag code which fails or misbehaves at runtime. Other Ruff
# codes (for example unused imports) are quality findings.
_RUFF_DEFECT_CODES: frozenset[str] = frozenset(
    {
        "F402",  # import shadowed by loop variable
        "F632",  # use of `is` with a literal
        "F701",  # break outside loop
        "F702",  # continue outside loop
        "F706",  # return outside function
        "F707",  # bare except not last
        "F722",  # syntax error in forward annotation
        "F811",  # redefinition of unused name
        "F821",  # undefined name
        "F823",  # local variable referenced before assignment
    }
)


def finding_key(finding: Finding) -> str:
    """Stable identifier used in every report. Never includes the tool message."""
    return f"{finding.tool}:{finding.rule_id}:{finding.path}:{finding.line}"


def classify(finding: Finding) -> FindingClass:
    """Return the class of ``finding`` from its tool, rule and severity alone."""
    if finding.severity == "info":
        return FindingClass.QUALITY
    if finding.tool == "symptom":
        # The user reported a problem here: always worth a root-cause pass.
        return FindingClass.PROBABLE
    if finding.tool == "heuristic":
        # Pattern matches are leads. Only the clearly dangerous ones go straight
        # to analysis; the rest wait for a human to judge them.
        return (
            FindingClass.PROBABLE
            if finding.severity == "high"
            else FindingClass.POTENTIAL
        )
    if finding.tool == "ruff":
        if finding.rule_id in _RUFF_DEFECT_CODES:
            return FindingClass.PROBABLE
        return FindingClass.QUALITY
    if finding.tool == "mypy":
        # A type error may be a real defect, but type checkers over-report on
        # dynamic code, so it is probable rather than confirmed.
        return FindingClass.PROBABLE
    # Bandit: only high severity is treated as probable without a human check.
    if finding.severity == "high":
        return FindingClass.PROBABLE
    return FindingClass.POTENTIAL


def validate_and_classify(finding: Finding, root: Path) -> FindingClass:
    """Classify ``finding`` after checking it still matches the snapshot.

    A finding whose file or line is not in the repository (stale scan, moved or
    shortened file, path that escapes the root) is never trusted: it goes to a
    human instead of into root-cause analysis.
    """
    if not line_exists(root, finding.path, finding.line):
        return FindingClass.HUMAN
    return classify(finding)
