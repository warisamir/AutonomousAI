"""Run a repository's tests inside the sandbox and summarise the outcome.

pytest exit codes: 0 passed, 1 tests failed, 5 nothing collected; anything else
(2 interrupted, 3 internal error, 4 usage error) means the run itself broke.
Repository code only ever runs through the ``SandboxRunner`` port.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from repo_agent.domain.ports import SandboxRunner
from repo_agent.domain.sandbox import SandboxLimits

MAX_EXCERPT_CHARS = 3000
_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped)")

PYTEST_BASE: tuple[str, ...] = (
    "python",
    "-m",
    "pytest",
    "-q",
    "--no-header",
    "-p",
    "no:cacheprovider",
)


class TestOutcome(StrEnum):
    __test__ = False  # not a pytest test class

    PASSED = "PASSED"
    FAILED = "FAILED"
    NO_TESTS = "NO_TESTS"
    ERROR = "ERROR"  # the run itself broke (collection error, internal error)
    TIMED_OUT = "TIMED_OUT"


class TestRunResult(BaseModel):
    __test__ = False

    model_config = ConfigDict(frozen=True)

    outcome: TestOutcome
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    duration_seconds: float
    # Tail of the output, already redacted and capped by the sandbox. Used to
    # tell the next repair attempt why the last one failed.
    excerpt: str = ""

    @property
    def green(self) -> bool:
        return self.outcome is TestOutcome.PASSED


def run_tests(
    sandbox: SandboxRunner,
    workspace: Path,
    limits: SandboxLimits,
    extra_args: Sequence[str] = (),
) -> TestRunResult:
    """Run pytest (plus ``extra_args``) on a throwaway copy of ``workspace``."""
    result = sandbox.run(workspace, [*PYTEST_BASE, *extra_args], limits)
    combined = f"{result.stdout}\n{result.stderr}"
    counts = _parse_counts(combined)
    excerpt = combined.strip()[-MAX_EXCERPT_CHARS:]

    if result.timed_out:
        outcome = TestOutcome.TIMED_OUT
    elif result.exit_code == 0:
        outcome = TestOutcome.PASSED
    elif result.exit_code == 1:
        outcome = TestOutcome.FAILED
    elif result.exit_code == 5:
        outcome = TestOutcome.NO_TESTS
    else:
        outcome = TestOutcome.ERROR
    return TestRunResult(
        outcome=outcome,
        passed=counts.get("passed", 0),
        failed=counts.get("failed", 0),
        errors=counts.get("error", 0) + counts.get("errors", 0),
        skipped=counts.get("skipped", 0),
        duration_seconds=result.duration_seconds,
        excerpt=excerpt,
    )


def _parse_counts(output: str) -> dict[str, int]:
    """Counts from pytest's final summary line, e.g. ``2 failed, 10 passed in 1s``."""
    for line in reversed([line for line in output.splitlines() if line.strip()]):
        found = _COUNT.findall(line)
        if found:
            return {word: int(number) for number, word in found}
    return {}
