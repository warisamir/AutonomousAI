from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.domain.sandbox import SandboxLimits, SandboxResult
from repo_agent.repair.loop import MAX_ATTEMPTS, attempt_fixes, is_test_file
from repo_agent.repair.ports import FixRequest, ReviewVerdict
from repo_agent.repair.workspace import FixWorkspace

FINDING = Finding(
    tool="ruff", rule_id="F401", severity="low", path="app.py", line=1, message="m"
)
REQUEST = FixRequest(finding=FINDING, cause="unused import")


def _diff(*paths: str) -> str:
    out = ""
    for path in paths:
        out += (
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        )
    return out


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path) -> FixWorkspace:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_bytes(b"x = 1\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_bytes(b"x = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return FixWorkspace(root, "Dev", "dev@example.invalid")


class ScriptedProposer:
    def __init__(self, *diffs: str | None) -> None:
        self.diffs = list(diffs)
        self.requests: list[FixRequest] = []

    def propose(self, request: FixRequest) -> str | None:
        self.requests.append(request)
        return self.diffs.pop(0) if self.diffs else None


class Reviewer:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.calls = 0

    def review(
        self, request: FixRequest, diff: str, test_summary: str
    ) -> ReviewVerdict:
        self.calls += 1
        return ReviewVerdict(
            approved=self.approve, concerns=() if self.approve else ("risky",)
        )


class Sandbox:
    """Exit codes per call: a list consumed in order (default 0 = green)."""

    def __init__(self, *codes: int) -> None:
        self.codes = list(codes)
        self.commands: list[list[str]] = []

    def run(
        self, workspace: Path, command: Sequence[str], limits: SandboxLimits
    ) -> SandboxResult:
        self.commands.append(list(command))
        code = self.codes.pop(0) if self.codes else 0
        return SandboxResult(
            exit_code=code,
            timed_out=False,
            stdout="1 passed in 0.1s"
            if code == 0
            else "1 failed in 0.1s\nassert 1 == 2",
            stderr="",
            output_truncated=False,
            duration_seconds=0.1,
        )


def _run(
    ws: FixWorkspace, proposer: ScriptedProposer, reviewer: Reviewer, sandbox: Sandbox
):  # type: ignore[no-untyped-def]
    return attempt_fixes(
        ws, "t1", REQUEST, proposer, reviewer, sandbox, SandboxLimits()
    )


def _branches(ws: FixWorkspace) -> list[str]:
    return _git(ws.path, "branch", "--format=%(refname:short)").split()


def test_happy_path_commits_on_an_agent_branch(workspace: FixWorkspace) -> None:
    out = _run(
        workspace,
        ScriptedProposer(_diff("app.py", "tests/test_app.py")),
        Reviewer(),
        Sandbox(),
    )

    assert out.ready and out.branch == "agent/fix-t1-1" and out.commit
    assert out.test_files == ("tests/test_app.py",)
    assert _git(workspace.path, "rev-parse", "main") == out.base_sha
    assert workspace.changed_files(out.base_sha) == ["app.py", "tests/test_app.py"]


def test_failing_baseline_blocks_before_any_model_call(workspace: FixWorkspace) -> None:
    proposer = ScriptedProposer(_diff("app.py", "tests/test_app.py"))

    out = _run(workspace, proposer, Reviewer(), Sandbox(1))

    assert not out.ready and "baseline" in out.reasons[0]
    assert proposer.requests == []


def test_no_tests_at_baseline_is_allowed(workspace: FixWorkspace) -> None:
    out = _run(
        workspace,
        ScriptedProposer(_diff("app.py", "tests/test_app.py")),
        Reviewer(),
        Sandbox(5),
    )

    assert out.ready


def test_policy_rejection_feeds_the_next_attempt(workspace: FixWorkspace) -> None:
    proposer = ScriptedProposer(
        _diff(".github/workflows/ci.yml"), _diff("app.py", "tests/test_app.py")
    )

    out = _run(workspace, proposer, Reviewer(), Sandbox())

    assert out.ready and [a.result for a in out.attempts] == [
        "patch rejected by policy",
        "accepted",
    ]
    assert "protected" in (proposer.requests[1].feedback or "")


def test_sensitive_change_stops_for_a_human_without_retrying(
    workspace: FixWorkspace,
) -> None:
    proposer = ScriptedProposer(
        _diff("pyproject.toml", "tests/test_app.py"),
        _diff("app.py", "tests/test_app.py"),
    )

    out = _run(workspace, proposer, Reviewer(), Sandbox())

    assert not out.ready and "human approval" in out.reasons[0]
    assert len(proposer.requests) == 1


def test_patch_without_a_test_is_rejected(workspace: FixWorkspace) -> None:
    out = _run(
        workspace,
        ScriptedProposer(_diff("app.py"), _diff("app.py", "tests/test_app.py")),
        Reviewer(),
        Sandbox(),
    )

    assert out.attempts[0].result == "patch has no test" and out.ready


def test_failing_new_tests_discard_the_branch_and_retry(
    workspace: FixWorkspace,
) -> None:
    good = _diff("app.py", "tests/test_app.py")
    # calls: baseline ok, unit FAIL, then (attempt 2) unit ok, regression ok
    out = _run(workspace, ScriptedProposer(good, good), Reviewer(), Sandbox(0, 1))

    assert out.ready and out.branch == "agent/fix-t1-2"
    assert "agent/fix-t1-1" not in _branches(workspace)
    assert [a.result for a in out.attempts] == ["new tests FAILED", "accepted"]


def test_regression_failure_is_not_accepted(workspace: FixWorkspace) -> None:
    good = _diff("app.py", "tests/test_app.py")
    out = _run(
        workspace,
        ScriptedProposer(good, good, good),
        Reviewer(),
        Sandbox(0, 0, 1, 0, 1, 0, 1),
    )

    assert not out.ready
    assert workspace.current_branch() == "main" and _branches(workspace) == ["main"]


def test_reviewer_rejection_blocks_commit(workspace: FixWorkspace) -> None:
    good = _diff("app.py", "tests/test_app.py")
    reviewer = Reviewer(approve=False)

    out = _run(workspace, ScriptedProposer(good, good, good), reviewer, Sandbox())

    assert not out.ready and reviewer.calls == MAX_ATTEMPTS
    assert _git(workspace.path, "rev-parse", "main") == out.base_sha
    assert _branches(workspace) == ["main"]


def test_attempts_are_capped(workspace: FixWorkspace) -> None:
    proposer = ScriptedProposer(*([None] * 10))

    out = _run(workspace, proposer, Reviewer(), Sandbox())

    assert not out.ready and len(proposer.requests) == MAX_ATTEMPTS


def test_unappliable_patch_leaves_main_clean(workspace: FixWorkspace) -> None:
    bad = _diff("app.py", "tests/test_app.py").replace("-x = 1", "-x = 999")

    out = _run(workspace, ScriptedProposer(bad, bad, bad), Reviewer(), Sandbox())

    assert not out.ready and (workspace.path / "app.py").read_bytes() == b"x = 1\n"
    assert _branches(workspace) == ["main"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_a.py", True),
        ("test_a.py", True),
        ("pkg/a_test.py", True),
        ("src/a.py", False),
        ("tests", False),
    ],
)
def test_is_test_file(path: str, expected: bool) -> None:
    assert is_test_file(path) is expected
