from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.indexing.models import DependencyEdge, DependencyGraph
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.rca.evidence import Evidence
from repo_agent.rca.pipeline import (
    MAX_INVESTIGATED,
    RcaPreconditionError,
    run_rca,
)
from repo_agent.rca.reasoning import Claim, NullReasoner
from tests.conftest import SHA_A

DONE = ExecutionStatus.COMPLETED
IP = ExecutionStatus.IN_PROGRESS
RCA_STAGES = [
    WorkflowStage.FINDING_VALIDATION,
    WorkflowStage.ROOT_CAUSE_ANALYSIS,
    WorkflowStage.IMPACT_ANALYSIS,
    WorkflowStage.EDGE_CASE_INVESTIGATION,
    WorkflowStage.SOLUTION_FEASIBILITY,
]


def _finding(
    path: str = "a.py", line: int = 2, rule: str = "F821", tool: str = "ruff"
) -> Finding:
    return Finding(
        tool=tool,  # type: ignore[arg-type]
        rule_id=rule,
        severity="medium",
        path=path,
        line=line,
        message="SECRET_MESSAGE",
    )


class CitingReasoner:
    def root_cause(self, finding: Finding) -> Claim | None:
        return Claim(
            text="cause", evidence=(Evidence(path=finding.path, line=finding.line),)
        )

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        return ()


class ExplodingReasoner:
    def root_cause(self, finding: Finding) -> Claim | None:
        raise RuntimeError("quoted source: password=hunter2")

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        return ()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("x = 1\ny = undefined\n")
    return root


@pytest.fixture
def scanned(store: SQLiteCheckpointStore) -> SQLiteCheckpointStore:
    thread = "t1"
    for stage in (
        WorkflowStage.START,
        WorkflowStage.REPOSITORY_CONNECT,
        WorkflowStage.REPOSITORY_CLONE,
        WorkflowStage.REPOSITORY_UNDERSTANDING,
        WorkflowStage.INDEX_CODEBASE,
        WorkflowStage.SCAN_REPOSITORY,
    ):
        store.append(thread, stage, DONE, commit_sha=SHA_A)
    return store


GRAPH = DependencyGraph(
    edges=(DependencyEdge(source="b.py", target="a.py", module="a", line=1),)
)


def test_runs_all_stages_in_order_and_ends_at_feasibility(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    final = run_rca(scanned, "t1", repo, [_finding()], GRAPH, CitingReasoner())

    history = scanned.history("t1")[6:]
    assert [(c.stage, c.status) for c in history] == [
        (stage, status) for stage in RCA_STAGES for status in (IP, DONE)
    ]
    assert final == history[-1]
    assert final.stage is WorkflowStage.SOLUTION_FEASIBILITY
    assert {c.commit_sha for c in history} == {SHA_A}


def test_reports_are_persisted_per_finding(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    key = "ruff:F821:a.py:2"
    run_rca(scanned, "t1", repo, [_finding()], GRAPH, CitingReasoner())
    by_stage = {c.stage: c.payload for c in scanned.history("t1") if c.status is DONE}

    assert by_stage[WorkflowStage.FINDING_VALIDATION]["classes"] == {key: "PROBABLE"}
    assert by_stage[WorkflowStage.ROOT_CAUSE_ANALYSIS][key]["verdict"] == "CONCLUSIVE"
    assert by_stage[WorkflowStage.IMPACT_ANALYSIS][key]["direct"] == ["b.py"]
    assert by_stage[WorkflowStage.SOLUTION_FEASIBILITY][key]["verdict"] == "FEASIBLE"


def test_null_reasoner_needs_human(scanned: SQLiteCheckpointStore, repo: Path) -> None:
    final = run_rca(scanned, "t1", repo, [_finding()], GRAPH, NullReasoner())

    assert final.payload["ruff:F821:a.py:2"]["verdict"] == "NEEDS_HUMAN"


def test_only_probable_findings_are_investigated(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    findings = [
        _finding(),
        _finding(rule="F401"),  # quality
        _finding(path="gone.py", line=1),  # stale -> human
    ]

    final = run_rca(scanned, "t1", repo, findings, GRAPH, NullReasoner())

    validation = next(
        c.payload
        for c in scanned.history("t1")
        if c.stage is WorkflowStage.FINDING_VALIDATION and c.status is DONE
    )
    assert validation["counts"] == {
        "PROBABLE": 1,
        "POTENTIAL": 0,
        "QUALITY": 1,
        "HUMAN": 1,
    }
    assert list(final.payload) == ["ruff:F821:a.py:2"]


def test_investigation_is_capped_and_overflow_is_counted(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    lines = "\n".join("x = 1" for _ in range(MAX_INVESTIGATED + 5))
    (repo / "big.py").write_text(lines + "\n")
    findings = [
        _finding(path="big.py", line=n + 1) for n in range(MAX_INVESTIGATED + 5)
    ]

    final = run_rca(scanned, "t1", repo, findings, GRAPH, NullReasoner())

    validation = next(
        c.payload
        for c in scanned.history("t1")
        if c.stage is WorkflowStage.FINDING_VALIDATION and c.status is DONE
    )
    assert len(final.payload) == MAX_INVESTIGATED
    assert validation["not_investigated"] == 5


def test_no_findings_still_completes(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    final = run_rca(scanned, "t1", repo, [], GRAPH, NullReasoner())

    assert final.stage is WorkflowStage.SOLUTION_FEASIBILITY
    assert final.payload == {}


def test_payloads_never_contain_message_or_source_text(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    run_rca(scanned, "t1", repo, [_finding()], GRAPH, CitingReasoner())

    everything = "".join(str(c.payload) for c in scanned.history("t1"))
    assert "SECRET_MESSAGE" not in everything
    assert "undefined" not in everything


@pytest.mark.parametrize("missing", ["no-thread", "wrong-stage", "in-progress"])
def test_precondition_is_enforced(
    store: SQLiteCheckpointStore, repo: Path, missing: str
) -> None:
    if missing == "wrong-stage":
        store.append("t1", WorkflowStage.START, DONE)
    if missing == "in-progress":
        for stage in list(WorkflowStage)[:5]:
            store.append("t1", stage, DONE)
        store.append("t1", WorkflowStage.SCAN_REPOSITORY, IP)

    with pytest.raises(RcaPreconditionError):
        run_rca(store, "t1", repo, [], GRAPH, NullReasoner())


def test_stage_failure_is_recorded_without_the_error_message(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    with pytest.raises(RuntimeError):
        run_rca(scanned, "t1", repo, [_finding()], GRAPH, ExplodingReasoner())

    last = scanned.latest("t1")
    assert last is not None
    assert (last.stage, last.status) == (
        WorkflowStage.ROOT_CAUSE_ANALYSIS,
        ExecutionStatus.FAILED,
    )
    assert last.payload == {"error": "RuntimeError"}
    assert "hunter2" not in str(last.payload)


class Crash(BaseException):
    """Simulates the process dying mid-stage (not caught by ``except Exception``)."""


class CountingReasoner:
    def __init__(self, crash: bool = False) -> None:
        self.cause_calls = 0
        self._crash = crash

    def root_cause(self, finding: Finding) -> Claim | None:
        self.cause_calls += 1
        if self._crash:
            raise Crash
        return Claim(
            text="cause", evidence=(Evidence(path=finding.path, line=finding.line),)
        )

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        return ()


def test_crash_mid_stage_resumes_without_repeating_finished_stages(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    with pytest.raises(Crash):
        run_rca(scanned, "t1", repo, [_finding()], GRAPH, CountingReasoner(crash=True))
    last = scanned.latest("t1")
    assert last is not None
    assert (last.stage, last.status) == (WorkflowStage.ROOT_CAUSE_ANALYSIS, IP)

    reasoner = CountingReasoner()
    final = run_rca(scanned, "t1", repo, [_finding()], GRAPH, reasoner)

    assert final.stage is WorkflowStage.SOLUTION_FEASIBILITY
    assert final.payload["ruff:F821:a.py:2"]["verdict"] == "FEASIBLE"
    validations = [
        c
        for c in scanned.history("t1")
        if c.stage is WorkflowStage.FINDING_VALIDATION and c.status is DONE
    ]
    assert len(validations) == 1  # not redone


def test_rerunning_a_finished_investigation_does_nothing_and_costs_nothing(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    first = run_rca(scanned, "t1", repo, [_finding()], GRAPH, CitingReasoner())
    count = len(scanned.history("t1"))
    reasoner = CountingReasoner()

    again = run_rca(scanned, "t1", repo, [_finding()], GRAPH, reasoner)

    assert again == first
    assert reasoner.cause_calls == 0
    assert len(scanned.history("t1")) == count


def test_resume_reuses_stored_root_causes_instead_of_paying_again(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    # Finish root cause, then crash later: the paid claim must not be requested again.
    class CrashesInEdgeCases(CountingReasoner):
        def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
            raise Crash

    first = CrashesInEdgeCases()
    with pytest.raises(Crash):
        run_rca(scanned, "t1", repo, [_finding()], GRAPH, first)
    assert first.cause_calls == 1

    second = CountingReasoner()
    final = run_rca(scanned, "t1", repo, [_finding()], GRAPH, second)

    assert second.cause_calls == 0
    assert final.payload["ruff:F821:a.py:2"]["verdict"] == "FEASIBLE"


def test_failed_stage_halts_for_a_human(
    scanned: SQLiteCheckpointStore, repo: Path
) -> None:
    with pytest.raises(RuntimeError):
        run_rca(scanned, "t1", repo, [_finding()], GRAPH, ExplodingReasoner())

    with pytest.raises(RcaPreconditionError):
        run_rca(scanned, "t1", repo, [_finding()], GRAPH, CitingReasoner())
