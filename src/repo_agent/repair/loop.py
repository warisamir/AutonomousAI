"""The bounded fix loop for one finding. No network, no GitHub, no pushing.

Each attempt: propose a diff, assess it, apply it on a fresh ``agent/fix-*``
branch, run the new tests and then the whole suite in the sandbox, ask the
independent reviewer, and commit only when every gate passes. A rejected
attempt is discarded and its reason is passed to the next one. After
``MAX_ATTEMPTS`` the finding is reported as blocked, not forced through.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict

from repo_agent.domain.ports import SandboxRunner
from repo_agent.domain.sandbox import SandboxLimits
from repo_agent.repair.patch_policy import PatchVerdict, assess_patch
from repo_agent.repair.ports import (
    FixProposer,
    FixRequest,
    PatchReviewer,
    ReviewVerdict,
)
from repo_agent.repair.workspace import FixWorkspace, PatchApplyError
from repo_agent.sandbox.test_runner import TestOutcome, TestRunResult, run_tests
from repo_agent.security.secrets import redact

MAX_ATTEMPTS = 3
MAX_FEEDBACK_CHARS = 1500


class AttemptRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempt: int
    result: str  # short condition, never patch or test content
    files: tuple[str, ...] = ()


class FixOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    ready: bool
    reasons: tuple[str, ...]
    base_sha: str
    branch: str | None = None
    commit: str | None = None
    attempts: tuple[AttemptRecord, ...] = ()
    test_files: tuple[str, ...] = ()
    unit: TestRunResult | None = None
    regression: TestRunResult | None = None
    review: ReviewVerdict | None = None
    baseline: TestRunResult | None = None


def is_test_file(path: str) -> bool:
    pure = PurePosixPath(path)
    name = pure.name
    return (
        "tests" in pure.parts[:-1]
        or "test" in pure.parts[:-1]
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def attempt_fixes(
    workspace: FixWorkspace,
    thread_id: str,
    request: FixRequest,
    proposer: FixProposer,
    reviewer: PatchReviewer,
    sandbox: SandboxRunner,
    limits: SandboxLimits,
    max_attempts: int = MAX_ATTEMPTS,
) -> FixOutcome:
    max_attempts = min(max_attempts, MAX_ATTEMPTS)
    base_sha = workspace.head_sha()
    base_branch = workspace.current_branch()

    baseline = run_tests(sandbox, workspace.path, limits)
    if baseline.outcome in (
        TestOutcome.FAILED,
        TestOutcome.ERROR,
        TestOutcome.TIMED_OUT,
    ):
        return FixOutcome(
            ready=False,
            reasons=(f"baseline tests are not passing ({baseline.outcome.value})",),
            base_sha=base_sha,
            baseline=baseline,
        )

    attempts: list[AttemptRecord] = []
    feedback: str | None = request.feedback
    for number in range(1, max_attempts + 1):
        current = request.model_copy(
            update={
                "feedback": redact(feedback)[:MAX_FEEDBACK_CHARS] if feedback else None
            }
        )
        diff = proposer.propose(current)
        if diff is None:
            attempts.append(AttemptRecord(attempt=number, result="no patch proposed"))
            feedback = "The previous reply contained no usable diff."
            continue

        assessment = assess_patch(diff)
        files = assessment.files
        if assessment.verdict is PatchVerdict.REJECTED:
            attempts.append(
                AttemptRecord(
                    attempt=number, result="patch rejected by policy", files=files
                )
            )
            feedback = "Patch rejected: " + "; ".join(assessment.reasons)
            continue
        if assessment.verdict is PatchVerdict.NEEDS_APPROVAL:
            attempts.append(
                AttemptRecord(
                    attempt=number, result="needs human approval", files=files
                )
            )
            return FixOutcome(
                ready=False,
                reasons=("needs human approval: " + "; ".join(assessment.reasons),),
                base_sha=base_sha,
                attempts=tuple(attempts),
                baseline=baseline,
            )
        test_files = tuple(path for path in files if is_test_file(path))
        if not test_files:
            attempts.append(
                AttemptRecord(attempt=number, result="patch has no test", files=files)
            )
            feedback = "The patch must add or change a test file."
            continue

        branch = workspace.create_branch(thread_id, number)
        try:
            workspace.apply(diff)
        except PatchApplyError:
            _abandon(workspace, base_branch, branch)
            attempts.append(
                AttemptRecord(attempt=number, result="patch did not apply", files=files)
            )
            feedback = (
                "The patch did not apply. Context lines must match the file exactly."
            )
            continue

        unit = run_tests(sandbox, workspace.path, limits, test_files)
        if not unit.green:
            _abandon(workspace, base_branch, branch)
            attempts.append(
                AttemptRecord(
                    attempt=number,
                    result=f"new tests {unit.outcome.value}",
                    files=files,
                )
            )
            feedback = "New tests did not pass:\n" + unit.excerpt
            continue
        regression = run_tests(sandbox, workspace.path, limits)
        if not regression.green:
            _abandon(workspace, base_branch, branch)
            attempts.append(
                AttemptRecord(
                    attempt=number,
                    result=f"full suite {regression.outcome.value}",
                    files=files,
                )
            )
            feedback = "The full suite failed:\n" + regression.excerpt
            continue

        summary = (
            f"new tests: {unit.passed} passed; full suite: {regression.passed} passed, "
            f"{regression.failed} failed"
        )
        review = reviewer.review(request, diff, summary)
        if not review.approved:
            _abandon(workspace, base_branch, branch)
            attempts.append(
                AttemptRecord(attempt=number, result="review rejected", files=files)
            )
            feedback = "Reviewer concerns: " + "; ".join(review.concerns)
            continue

        commit = workspace.commit(_message(request))
        attempts.append(AttemptRecord(attempt=number, result="accepted", files=files))
        return FixOutcome(
            ready=True,
            reasons=("all gates passed",),
            base_sha=base_sha,
            branch=branch,
            commit=commit,
            attempts=tuple(attempts),
            test_files=test_files,
            unit=unit,
            regression=regression,
            review=review,
            baseline=baseline,
        )

    workspace.switch(base_branch)
    return FixOutcome(
        ready=False,
        reasons=(f"no acceptable fix after {max_attempts} attempts",),
        base_sha=base_sha,
        attempts=tuple(attempts),
        baseline=baseline,
    )


def _abandon(workspace: FixWorkspace, base_branch: str, branch: str) -> None:
    workspace.discard_changes()
    workspace.switch(base_branch)
    workspace.delete_branch(branch)


def _message(request: FixRequest) -> str:
    finding = request.finding
    return redact(
        f"Fix {finding.tool} {finding.rule_id} in {finding.path}\n\n"
        f"{request.cause[:600]}\n\nAdds a regression test."
    )
