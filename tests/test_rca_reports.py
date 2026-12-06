from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.indexing.models import DependencyEdge, DependencyGraph
from repo_agent.rca.evidence import Evidence
from repo_agent.rca.feasibility import (
    MAX_FEASIBLE_IMPACT,
    Feasibility,
    assess_feasibility,
)
from repo_agent.rca.impact import MAX_REPORTED_IMPORTERS, impact_of
from repo_agent.rca.reasoning import Claim, NullReasoner
from repo_agent.rca.root_cause import (
    RootCauseReport,
    RootCauseVerdict,
    investigate_edge_cases,
    investigate_root_cause,
)

FINDING = Finding(
    tool="ruff", rule_id="F821", severity="medium", path="a.py", line=2, message="m"
)


class StubReasoner:
    def __init__(
        self, cause: Claim | None = None, edges: tuple[Claim, ...] = ()
    ) -> None:
        self._cause = cause
        self._edges = edges

    def root_cause(self, finding: Finding) -> Claim | None:
        return self._cause

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        return self._edges


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "a.py").write_text("x = 1\ny = undefined\nz = 3\n")
    return tmp_path


# --- root cause: the evidence rule ------------------------------------------


def test_null_reasoner_is_always_inconclusive(root: Path) -> None:
    report = investigate_root_cause(FINDING, root, NullReasoner())

    assert report.verdict is RootCauseVerdict.INCONCLUSIVE
    assert report.cause is None
    assert report.evidence == ()


def test_cause_without_evidence_is_inconclusive(root: Path) -> None:
    reasoner = StubReasoner(Claim(text="name is never defined"))

    report = investigate_root_cause(FINDING, root, reasoner)

    assert report.verdict is RootCauseVerdict.INCONCLUSIVE
    assert report.reason == "no evidence cited"
    assert report.cause is None  # an unsupported claim is not stored


def test_cause_with_fabricated_evidence_is_inconclusive(root: Path) -> None:
    claim = Claim(text="bad", evidence=(Evidence(path="a.py", line=500),))

    report = investigate_root_cause(FINDING, root, StubReasoner(claim))

    assert report.verdict is RootCauseVerdict.INCONCLUSIVE
    assert report.cause is None


def test_cause_with_one_bad_citation_among_good_is_inconclusive(root: Path) -> None:
    claim = Claim(
        text="mixed",
        evidence=(Evidence(path="a.py", line=2), Evidence(path="nope.py", line=1)),
    )

    report = investigate_root_cause(FINDING, root, StubReasoner(claim))

    assert report.verdict is RootCauseVerdict.INCONCLUSIVE


def test_cause_with_verified_evidence_is_conclusive(root: Path) -> None:
    claim = Claim(
        text="y uses an undefined name", evidence=(Evidence(path="a.py", line=2),)
    )

    report = investigate_root_cause(FINDING, root, StubReasoner(claim))

    assert report.verdict is RootCauseVerdict.CONCLUSIVE
    assert report.cause == "y uses an undefined name"
    assert report.evidence == claim.evidence
    assert report.finding == "ruff:F821:a.py:2"


def test_report_holds_no_source_text(root: Path) -> None:
    claim = Claim(text="cause", evidence=(Evidence(path="a.py", line=2),))

    dumped = investigate_root_cause(
        FINDING, root, StubReasoner(claim)
    ).model_dump_json()

    assert "undefined" not in dumped  # file content never copied into the report


# --- edge cases ---------------------------------------------------------------


def test_edge_cases_keep_only_verified_claims(root: Path) -> None:
    good = Claim(text="empty input", evidence=(Evidence(path="a.py", line=1),))
    bad = Claim(text="invented", evidence=(Evidence(path="a.py", line=99),))
    uncited = Claim(text="no citation")

    report = investigate_edge_cases(
        FINDING, root, StubReasoner(edges=(good, bad, uncited))
    )

    assert report.verified == (good,)
    assert report.rejected == 2


def test_edge_cases_empty_for_null_reasoner(root: Path) -> None:
    report = investigate_edge_cases(FINDING, root, NullReasoner())

    assert (report.verified, report.rejected) == ((), 0)


# --- impact -------------------------------------------------------------------


def _graph(*pairs: tuple[str, str]) -> DependencyGraph:
    return DependencyGraph(
        edges=tuple(
            DependencyEdge(source=s, target=t, module="m", line=1) for s, t in pairs
        )
    )


def test_impact_walks_importers_transitively() -> None:
    graph = _graph(
        ("b.py", "a.py"), ("c.py", "b.py"), ("d.py", "c.py"), ("x.py", "y.py")
    )

    report = impact_of(graph, "a.py")

    assert report.direct == ("b.py",)
    assert report.transitive == ("b.py", "c.py", "d.py")
    assert report.transitive_total == 3
    assert report.truncated is False


def test_impact_terminates_on_cycles_and_excludes_self() -> None:
    graph = _graph(("b.py", "a.py"), ("a.py", "b.py"), ("a.py", "a.py"))

    report = impact_of(graph, "a.py")

    assert report.transitive == ("b.py",)


def test_impact_of_isolated_file_is_empty() -> None:
    report = impact_of(_graph(("b.py", "c.py")), "a.py")

    assert (report.direct, report.transitive_total) == ((), 0)


def test_impact_is_truncated_past_the_cap() -> None:
    count = MAX_REPORTED_IMPORTERS + 5
    graph = _graph(*((f"f{n:04}.py", "a.py") for n in range(count)))

    report = impact_of(graph, "a.py")

    assert report.truncated is True
    assert report.transitive_total == count
    assert len(report.transitive) == MAX_REPORTED_IMPORTERS


# --- feasibility ----------------------------------------------------------------


def _conclusive() -> RootCauseReport:
    return RootCauseReport(
        finding="k",
        verdict=RootCauseVerdict.CONCLUSIVE,
        cause="c",
        evidence=(Evidence(path="a.py", line=1),),
        reason="ok",
    )


def _inconclusive() -> RootCauseReport:
    return RootCauseReport(
        finding="k", verdict=RootCauseVerdict.INCONCLUSIVE, reason="no cause proposed"
    )


def _impact(total: int) -> object:
    graph = _graph(*((f"f{n:04}.py", "a.py") for n in range(total)))
    return impact_of(graph, "a.py")


def test_feasible_when_conclusive_and_narrow() -> None:
    report = assess_feasibility(_conclusive(), _impact(MAX_FEASIBLE_IMPACT))  # type: ignore[arg-type]

    assert report.verdict is Feasibility.FEASIBLE


def test_needs_human_when_inconclusive() -> None:
    report = assess_feasibility(_inconclusive(), _impact(0))  # type: ignore[arg-type]

    assert report.verdict is Feasibility.NEEDS_HUMAN
    assert "inconclusive" in report.reasons[0]


def test_needs_human_when_impact_too_wide() -> None:
    report = assess_feasibility(_conclusive(), _impact(MAX_FEASIBLE_IMPACT + 1))  # type: ignore[arg-type]

    assert report.verdict is Feasibility.NEEDS_HUMAN


def test_needs_human_lists_every_reason() -> None:
    report = assess_feasibility(_inconclusive(), _impact(MAX_FEASIBLE_IMPACT + 1))  # type: ignore[arg-type]

    assert len(report.reasons) == 2
