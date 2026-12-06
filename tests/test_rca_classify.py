from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.rca.classify import (
    FindingClass,
    classify,
    finding_key,
    validate_and_classify,
)
from repo_agent.rca.evidence import Evidence, line_exists, verify_evidence


def _finding(
    tool: str = "ruff",
    rule: str = "F821",
    severity: str = "medium",
    path: str = "a.py",
    line: int = 1,
) -> Finding:
    return Finding(
        tool=tool,  # type: ignore[arg-type]
        rule_id=rule,
        severity=severity,  # type: ignore[arg-type]
        path=path,
        line=line,
        message="secret-looking message",
    )


@pytest.mark.parametrize(
    ("finding", "expected"),
    [
        (_finding(rule="F821"), FindingClass.PROBABLE),
        (_finding(rule="F401"), FindingClass.QUALITY),
        (_finding(rule="F821", severity="info"), FindingClass.QUALITY),
        (_finding(tool="mypy", rule="arg-type"), FindingClass.PROBABLE),
        (_finding(tool="bandit", rule="B602", severity="high"), FindingClass.PROBABLE),
        (_finding(tool="bandit", rule="B101", severity="low"), FindingClass.POTENTIAL),
        (
            _finding(tool="bandit", rule="B101", severity="medium"),
            FindingClass.POTENTIAL,
        ),
    ],
)
def test_classification_rules(finding: Finding, expected: FindingClass) -> None:
    assert classify(finding) is expected


def test_no_rule_produces_confirmed() -> None:
    assert "CONFIRMED" not in {member.value for member in FindingClass}


def test_finding_key_excludes_message() -> None:
    key = finding_key(_finding(path="pkg/m.py", line=7))

    assert key == "ruff:F821:pkg/m.py:7"
    assert "secret" not in key


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "a.py").write_text("x = 1\ny = 2\nz = 3\n")
    return tmp_path


def test_valid_finding_is_classified_normally(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    assert validate_and_classify(_finding(line=3), root) is FindingClass.PROBABLE


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("missing.py", 1),  # file gone
        ("a.py", 4),  # line past end of file
        ("../a.py", 1),  # escapes the root
        ("/etc/passwd", 1),  # absolute
        ("C:/Windows/win.ini", 1),  # drive letter
        (r"a.py\..\a.py", 1),  # backslashes
    ],
)
def test_stale_or_unsafe_finding_goes_to_human(
    tmp_path: Path, path: str, line: int
) -> None:
    root = _repo(tmp_path)

    assert validate_and_classify(_finding(path=path, line=line), root) is (
        FindingClass.HUMAN
    )


def test_symlinked_file_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    outside.write_text("x = 1\n")
    try:
        (root / "link.py").symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation not permitted on this system")

    assert line_exists(root, "link.py", 1) is False


def test_oversized_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    monkeypatch.setattr("repo_agent.rca.evidence.MAX_EVIDENCE_BYTES", 5)

    assert line_exists(root, "a.py", 1) is False


def test_verify_evidence_needs_at_least_one_valid_citation(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    assert verify_evidence(root, ()) is False
    assert verify_evidence(root, (Evidence(path="a.py", line=2),)) is True
    assert (
        verify_evidence(
            root, (Evidence(path="a.py", line=2), Evidence(path="a.py", line=99))
        )
        is False
    )
