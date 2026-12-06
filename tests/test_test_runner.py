from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from repo_agent.domain.sandbox import (
    SandboxLimits,
    SandboxResult,
    SandboxUnavailableError,
)
from repo_agent.sandbox.docker import DockerSandbox
from repo_agent.sandbox.test_runner import (
    MAX_EXCERPT_CHARS,
    PYTEST_BASE,
    TestOutcome,
    run_tests,
)


class FakeSandbox:
    def __init__(self, result: SandboxResult) -> None:
        self.result = result
        self.commands: list[list[str]] = []

    def run(
        self, workspace: Path, command: Sequence[str], limits: SandboxLimits
    ) -> SandboxResult:
        self.commands.append(list(command))
        return self.result


def _result(
    exit_code: int | None, stdout: str = "", stderr: str = "", timed_out: bool = False
) -> SandboxResult:
    return SandboxResult(
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        output_truncated=False,
        duration_seconds=1.5,
    )


def _run(result: SandboxResult, tmp_path: Path, *extra: str):  # type: ignore[no-untyped-def]
    sandbox = FakeSandbox(result)
    outcome = run_tests(sandbox, tmp_path, SandboxLimits(), extra)
    return outcome, sandbox


@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [
        (0, TestOutcome.PASSED),
        (1, TestOutcome.FAILED),
        (5, TestOutcome.NO_TESTS),
        (2, TestOutcome.ERROR),
        (3, TestOutcome.ERROR),
        (4, TestOutcome.ERROR),
        (137, TestOutcome.ERROR),  # killed, for example by the memory limit
    ],
)
def test_exit_codes_map_to_outcomes(
    exit_code: int, expected: TestOutcome, tmp_path: Path
) -> None:
    outcome, _ = _run(_result(exit_code), tmp_path)

    assert outcome.outcome is expected
    assert outcome.green is (expected is TestOutcome.PASSED)


def test_timeout_wins_over_exit_code(tmp_path: Path) -> None:
    outcome, _ = _run(_result(None, timed_out=True), tmp_path)

    assert outcome.outcome is TestOutcome.TIMED_OUT and not outcome.green


def test_counts_are_parsed_from_the_summary_line(tmp_path: Path) -> None:
    out = "F.\n=== 1 failed, 3 passed, 2 skipped in 0.12s ==="

    outcome, _ = _run(_result(1, stdout=out), tmp_path)

    assert (outcome.failed, outcome.passed, outcome.skipped) == (1, 3, 2)


def test_collection_errors_are_counted(tmp_path: Path) -> None:
    outcome, _ = _run(_result(2, stdout="=== 2 errors in 0.1s ==="), tmp_path)

    assert outcome.errors == 2 and outcome.outcome is TestOutcome.ERROR


def test_unparseable_output_gives_zero_counts(tmp_path: Path) -> None:
    outcome, _ = _run(_result(0, stdout="no summary here"), tmp_path)

    assert (outcome.passed, outcome.failed) == (0, 0)


def test_excerpt_is_the_capped_tail_of_the_output(tmp_path: Path) -> None:
    noisy = "x" * (MAX_EXCERPT_CHARS * 3) + "THE-END"

    outcome, _ = _run(_result(1, stdout=noisy), tmp_path)

    assert len(outcome.excerpt) <= MAX_EXCERPT_CHARS
    assert outcome.excerpt.endswith("THE-END")


def test_command_is_pytest_with_extra_arguments(tmp_path: Path) -> None:
    _, sandbox = _run(_result(0), tmp_path, "tests/test_new.py", "-x")

    assert sandbox.commands == [[*PYTEST_BASE, "tests/test_new.py", "-x"]]
    assert "no:cacheprovider" in sandbox.commands[0]


# --- real sandbox (needs Docker and the repo-agent-sandbox image) ---------------

SANDBOX_IMAGE = "repo-agent-sandbox:1"


def _image_ready() -> bool:
    try:
        DockerSandbox(SANDBOX_IMAGE).ensure_available()
    except SandboxUnavailableError:
        return False
    return True


needs_image = pytest.mark.skipif(
    not _image_ready(), reason="build docker/sandbox.Dockerfile first"
)


def _project(root: Path, test_body: str) -> Path:
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_calc.py").write_text(f"from calc import add\n\n{test_body}\n")
    return root


@needs_image
def test_real_passing_suite(tmp_path: Path) -> None:
    project = _project(tmp_path, "def test_add():\n    assert add(1, 2) == 3\n")

    outcome = run_tests(DockerSandbox(SANDBOX_IMAGE), project, SandboxLimits())

    assert outcome.outcome is TestOutcome.PASSED and outcome.passed == 1


@needs_image
def test_real_failing_suite_reports_why(tmp_path: Path) -> None:
    project = _project(tmp_path, "def test_add():\n    assert add(1, 2) == 99\n")

    outcome = run_tests(DockerSandbox(SANDBOX_IMAGE), project, SandboxLimits())

    assert outcome.outcome is TestOutcome.FAILED and outcome.failed == 1
    assert "assert" in outcome.excerpt


@needs_image
def test_real_run_cannot_reach_the_network_or_change_the_project(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        "import socket\n\n"
        "def test_network_blocked():\n"
        "    try:\n"
        "        socket.create_connection(('1.1.1.1', 53), timeout=3)\n"
        "    except OSError:\n"
        "        return\n"
        "    raise AssertionError('network reachable')\n\n"
        "def test_writes_stay_in_the_copy():\n"
        "    open('scratch.txt', 'w').write('x')\n",
    )

    outcome = run_tests(DockerSandbox(SANDBOX_IMAGE), project, SandboxLimits())

    assert outcome.green
    assert not (project / "scratch.txt").exists()
