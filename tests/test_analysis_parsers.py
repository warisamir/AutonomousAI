"""Parser tests built from canned tool output (no tools are run here)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repo_agent.analysis.findings import MAX_MESSAGE_CHARS, normalise_path
from repo_agent.analysis.parsers import (
    ParseError,
    parse_bandit,
    parse_mypy,
    parse_ruff,
)

ROOT = Path(__file__).resolve().parent  # any real directory works as the root


def _ruff_item(filename: str, code: str, row: int, message: str) -> dict[str, object]:
    return {
        "code": code,
        "filename": filename,
        "location": {"column": 1, "row": row},
        "message": message,
        "name": "rule-name",
    }


def test_ruff_maps_rows_to_findings() -> None:
    text = json.dumps(
        [_ruff_item(str(ROOT / "bad.py"), "F401", 1, "`os` imported but unused")]
    )
    result = parse_ruff(text, ROOT)
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.tool == "ruff"
    assert finding.rule_id == "F401"
    assert finding.severity == "medium"
    assert finding.path == "bad.py"
    assert finding.line == 1


def test_ruff_empty_array_is_no_findings() -> None:
    result = parse_ruff("[]", ROOT)
    assert result.findings == ()
    assert result.dropped_out_of_tree == 0


def test_ruff_rejects_non_array() -> None:
    with pytest.raises(ParseError):
        parse_ruff("{}", ROOT)


def test_ruff_rejects_bad_json() -> None:
    with pytest.raises(ParseError):
        parse_ruff("not json", ROOT)


def test_ruff_rejects_missing_row() -> None:
    item = _ruff_item("a.py", "F401", 1, "m")
    item["location"] = {"column": 1}
    with pytest.raises(ParseError):
        parse_ruff(json.dumps([item]), ROOT)


BANDIT_SAMPLE = {
    "errors": [],
    "results": [
        {
            "filename": ".\\bad.py",
            "issue_severity": "HIGH",
            "issue_text": "subprocess call with shell=True identified, security issue.",
            "line_number": 5,
            "test_id": "B602",
        },
        {
            "filename": "./bad.py",
            "issue_severity": "LOW",
            "issue_text": "Consider possible security implications.",
            "line_number": 2,
            "test_id": "B404",
        },
    ],
}


def test_bandit_maps_severity_and_paths() -> None:
    result = parse_bandit(json.dumps(BANDIT_SAMPLE), ROOT)
    assert [f.severity for f in result.findings] == ["high", "low"]
    assert [f.path for f in result.findings] == ["bad.py", "bad.py"]
    assert [f.rule_id for f in result.findings] == ["B602", "B404"]
    assert result.notes == ()


def test_bandit_reports_analysis_errors_as_notes() -> None:
    document = {**BANDIT_SAMPLE, "errors": [{"filename": "x.py"}]}
    result = parse_bandit(json.dumps(document), ROOT)
    assert result.notes == ("bandit could not analyse 1 file(s)",)


def test_bandit_unknown_severity_is_low() -> None:
    document = json.loads(json.dumps(BANDIT_SAMPLE))
    document["results"][0]["issue_severity"] = "UNDEFINED"
    result = parse_bandit(json.dumps(document), ROOT)
    assert result.findings[0].severity == "low"


def test_bandit_rejects_missing_results() -> None:
    with pytest.raises(ParseError):
        parse_bandit("{}", ROOT)


MYPY_SAMPLE = "\n".join(
    [
        json.dumps(
            {
                "file": "typed.py",
                "line": 2,
                "column": 11,
                "message": 'Incompatible return value type (got "str", expected "int")',
                "code": "return-value",
                "severity": "error",
            }
        ),
        json.dumps(
            {
                "file": "typed.py",
                "line": 3,
                "column": 1,
                "message": "See docs",
                "code": None,
                "severity": "note",
            }
        ),
    ]
)


def test_mypy_reads_one_object_per_line() -> None:
    result = parse_mypy(MYPY_SAMPLE, ROOT)
    assert [f.rule_id for f in result.findings] == ["return-value", "mypy"]
    assert [f.severity for f in result.findings] == ["medium", "info"]


def test_mypy_rejects_non_json_line() -> None:
    with pytest.raises(ParseError):
        parse_mypy("garbage\n", ROOT)


def test_out_of_tree_paths_are_dropped_and_counted() -> None:
    text = json.dumps(
        [
            _ruff_item("../outside.py", "F401", 1, "m"),
            _ruff_item("/etc/passwd", "F401", 1, "m"),
            _ruff_item("inside.py", "F401", 2, "m"),
        ]
    )
    result = parse_ruff(text, ROOT)
    assert [f.path for f in result.findings] == ["inside.py"]
    assert result.dropped_out_of_tree == 2


def test_long_messages_are_capped() -> None:
    long_text = "x" * (MAX_MESSAGE_CHARS * 3)
    result = parse_ruff(json.dumps([_ruff_item("a.py", "F1", 1, long_text)]), ROOT)
    assert len(result.findings[0].message) == MAX_MESSAGE_CHARS


def test_normalise_path_relative_forms() -> None:
    assert normalise_path("./a/b.py", ROOT) == "a/b.py"
    assert normalise_path(".\\a\\b.py", ROOT) == "a/b.py"
    assert normalise_path("a/./b.py", ROOT) == "a/b.py"


def test_normalise_path_refuses_traversal() -> None:
    assert normalise_path("../x.py", ROOT) is None
    assert normalise_path("a/../../x.py", ROOT) is None


def test_normalise_path_refuses_absolute_outside_root(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.py"
    assert normalise_path(str(outside), ROOT) is None


def test_normalise_path_accepts_absolute_inside_root() -> None:
    inside = ROOT / "sub" / "mod.py"
    assert normalise_path(str(inside), ROOT) == "sub/mod.py"
