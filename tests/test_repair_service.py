from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from repo_agent.domain.sandbox import SandboxLimits, SandboxResult
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.repair.ports import FixRequest, ReviewVerdict
from repo_agent.repair.records import FixRecord
from repo_agent.repair.service import RepairPreconditionError, run_repair

S = WorkflowStage
KEY = "ruff:F821:app.py:1"
SHA = "a" * 40
DIFF = (
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n"
    "+++ b/tests/test_app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
)


class Proposer:
    def __init__(self, diff: str | None = DIFF) -> None:
        self.diff = diff

    def propose(self, request: FixRequest) -> str | None:
        return self.diff


class Reviewer:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve

    def review(
        self, request: FixRequest, diff: str, test_summary: str
    ) -> ReviewVerdict:
        return ReviewVerdict(
            approved=self.approve, concerns=() if self.approve else ("no",)
        )


class Sandbox:
    def run(
        self, workspace: Path, command: Sequence[str], limits: SandboxLimits
    ) -> SandboxResult:
        return SandboxResult(
            exit_code=0, timed_out=False, stdout="1 passed in 0.1s", stderr="",
            output_truncated=False, duration_seconds=0.1,
        )  # fmt: skip


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_bytes(b"x = 1\n")
    (root / "tests" / "test_app.py").write_bytes(b"x = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _thread(
    tmp_path: Path,
    *,
    verdict: str = "CONCLUSIVE",
    feasible: str = "FEASIBLE",
    path: str = "app.py",
) -> SQLiteCheckpointStore:
    store = SQLiteCheckpointStore(tmp_path / "c.db")
    key = f"ruff:F821:{path}:1"
    for stage in (
        S.START,
        S.REPOSITORY_CONNECT,
        S.REPOSITORY_CLONE,
        S.REPOSITORY_UNDERSTANDING,
        S.INDEX_CODEBASE,
    ):
        store.append("t1", stage, ExecutionStatus.COMPLETED, commit_sha=SHA)
    store.append("t1", S.SCAN_REPOSITORY, ExecutionStatus.COMPLETED, commit_sha=SHA, payload={
        "findings": [{"tool": "ruff", "rule_id": "F821", "severity": "medium", "path": path, "line": 1}]})  # fmt: skip
    store.append(
        "t1",
        S.FINDING_VALIDATION,
        ExecutionStatus.COMPLETED,
        commit_sha=SHA,
        payload={},
    )
    store.append("t1", S.ROOT_CAUSE_ANALYSIS, ExecutionStatus.COMPLETED, commit_sha=SHA, payload={
        key: {"verdict": verdict, "cause": "undefined name", "evidence": [{"path": path, "line": 1}]}})  # fmt: skip
    for stage in (S.IMPACT_ANALYSIS, S.EDGE_CASE_INVESTIGATION):
        store.append("t1", stage, ExecutionStatus.COMPLETED, commit_sha=SHA, payload={})
    store.append("t1", S.SOLUTION_FEASIBILITY, ExecutionStatus.COMPLETED, commit_sha=SHA, payload={
        key: {"verdict": feasible, "reasons": []}})  # fmt: skip
    return store


def _run(store, tmp_path, source, key=KEY, proposer=None, reviewer=None):  # type: ignore[no-untyped-def]
    return run_repair(
        store, "t1", key, source, tmp_path / "ws", proposer or Proposer(), reviewer or Reviewer(),
        Sandbox(), SandboxLimits(), ("Dev", "dev@example.invalid"),
    )  # fmt: skip


def test_validated_fix_ends_at_the_gates_ready_for_publishing(
    tmp_path: Path, source: Path
) -> None:
    store = _thread(tmp_path)
    before = _git(source, "rev-parse", "HEAD")

    record = _run(store, tmp_path, source)

    assert record.ready and record.branch == "agent/fix-t1-1" and record.commit
    assert record.files == ("app.py", "tests/test_app.py")
    last = store.latest("t1")
    assert last is not None and last.stage is S.VALIDATION_GATES
    assert FixRecord.from_payload(last.payload) == record
    # The original project is untouched; the fix lives in the workspace copy.
    assert _git(source, "rev-parse", "HEAD") == before
    assert (source / "app.py").read_bytes() == b"x = 1\n"
    assert _git(tmp_path / "ws" / "t1", "rev-parse", "agent/fix-t1-1") == record.commit
    stages = [
        c.stage for c in store.history("t1") if c.status is ExecutionStatus.COMPLETED
    ]
    assert stages[-8:] == [
        S.CREATE_BRANCH, S.IMPLEMENT_FIX, S.WRITE_TESTS, S.EXECUTE_UNIT_TESTS,
        S.EXECUTE_INTEGRATION_TESTS, S.EXECUTE_REGRESSION_TESTS, S.INDEPENDENT_REVIEW, S.VALIDATION_GATES,
    ]  # fmt: skip


def test_a_rejected_fix_ends_blocked_with_reasons(tmp_path: Path, source: Path) -> None:
    store = _thread(tmp_path)

    record = _run(store, tmp_path, source, reviewer=Reviewer(approve=False))

    assert not record.ready and "no acceptable fix" in record.reasons[0]
    last = store.latest("t1")
    assert last is not None and last.stage is S.BLOCKED
    done = [
        c.stage for c in store.history("t1") if c.status is ExecutionStatus.COMPLETED
    ]
    assert done[-3:] == [S.VALIDATION_GATES, S.REPORT_BLOCKER, S.BLOCKED]
    assert _git(tmp_path / "ws" / "t1", "branch", "--format=%(refname:short)") == "main"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"verdict": "INCONCLUSIVE"}, "conclusive"),
        ({"feasible": "NEEDS_HUMAN"}, "FEASIBLE"),
    ],
)
def test_only_feasible_conclusive_findings_are_fixed(
    tmp_path: Path, source: Path, kwargs: dict[str, str], message: str
) -> None:
    store = _thread(tmp_path, **kwargs)

    with pytest.raises(RepairPreconditionError, match=message):
        _run(store, tmp_path, source)

    assert not (tmp_path / "ws").exists()


def test_other_languages_are_not_patched(tmp_path: Path, source: Path) -> None:
    store = _thread(tmp_path, path="Service.java")

    with pytest.raises(RepairPreconditionError, match="Python"):
        _run(store, tmp_path, source, key="ruff:F821:Service.java:1")


def test_unknown_finding_and_wrong_thread_state_are_refused(
    tmp_path: Path, source: Path
) -> None:
    store = _thread(tmp_path)
    with pytest.raises(RepairPreconditionError):
        _run(store, tmp_path, source, key="ruff:F821:other.py:9")
    empty = SQLiteCheckpointStore(tmp_path / "e.db")
    with pytest.raises(RepairPreconditionError):
        _run(empty, tmp_path, source)


def test_a_second_repair_of_the_same_thread_is_refused_and_recorded(
    tmp_path: Path, source: Path
) -> None:
    store = _thread(tmp_path)
    _run(store, tmp_path, source)
    (tmp_path / "x").mkdir()
    other = _thread(tmp_path / "x")

    with pytest.raises(ValueError):
        _run(other, tmp_path, source)  # workspace for t1 already exists

    last = other.latest("t1")
    assert (
        last is not None
        and last.stage is S.FAILED
        and last.payload == {"error": "ValueError"}
    )
