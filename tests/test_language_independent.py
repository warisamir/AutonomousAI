from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.analysis.findings import Finding
from repo_agent.analysis.heuristics import scan_heuristics
from repo_agent.analysis.symptom import locate_symptom, words_of
from repo_agent.indexing.models import DependencyGraph
from repo_agent.rca.classify import FindingClass, classify
from repo_agent.rca.feasibility import Feasibility, assess_feasibility
from repo_agent.rca.impact import impact_of
from repo_agent.rca.root_cause import RootCauseReport, RootCauseVerdict

SECRET_VALUE = "Zq7" + "Kd3Lm9Pw2Xr"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _rules(findings: list[Finding]) -> set[str]:
    return {finding.rule_id for finding in findings}


def test_rules_fire_across_languages_with_file_and_line(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "A.java",
        'class A {\n  void f() { st.executeQuery("select " + id); }\n}\n',
    )
    _write(tmp_path, "b.ts", "const agent = { rejectUnauthorized: false };\n")
    _write(tmp_path, "c.go", "cfg := &tls.Config{InsecureSkipVerify: true}\n")
    _write(tmp_path, "d.py", "try:\n    x()\nexcept Exception: pass\n")
    _write(tmp_path, "e.java", "try { go(); } catch (Exception e) {}\n")

    found = {(f.path, f.rule_id, f.line) for f in scan_heuristics(tmp_path)}

    assert ("A.java", "sql-string-concatenation", 2) in found
    assert ("b.ts", "tls-verification-disabled", 1) in found
    assert ("c.go", "tls-verification-disabled", 1) in found
    assert ("d.py", "swallowed-exception", 3) in found
    assert ("e.java", "swallowed-exception", 1) in found


def test_credential_is_reported_by_location_never_by_value(tmp_path: Path) -> None:
    _write(tmp_path, "cfg.js", f'const apiKey = "{SECRET_VALUE}";\n')

    findings = scan_heuristics(tmp_path)

    assert _rules(findings) == {"hardcoded-credential"}
    assert SECRET_VALUE not in findings[0].model_dump_json()


@pytest.mark.parametrize(
    "line",
    [
        'password = "changeme-please"',
        "const token = process.env.TOKEN_VALUE_X;",
        'apiKey = "${API_KEY_FROM_ENV}"',
        '// password = "Zq7Kd3Lm9Pw2Xr"',
        '# secret = "Zq7Kd3Lm9Pw2Xr"',
    ],
)
def test_placeholders_comments_and_env_lookups_are_not_flagged(
    tmp_path: Path, line: str
) -> None:
    _write(tmp_path, "x.js", line + "\n")

    assert scan_heuristics(tmp_path) == []


def test_non_source_files_minified_lines_and_excluded_dirs_are_skipped(
    tmp_path: Path,
) -> None:
    bad = "rejectUnauthorized: false\n"
    _write(tmp_path, "notes.md", bad)
    _write(tmp_path, "node_modules/lib.js", bad)
    _write(tmp_path, "target/Gen.java", bad)
    _write(tmp_path, "min.js", "x" * 500 + bad)

    assert scan_heuristics(tmp_path) == []


def test_per_rule_findings_are_capped(tmp_path: Path) -> None:
    _write(tmp_path, "many.js", "x = { rejectUnauthorized: false };\n" * 200)

    assert len(scan_heuristics(tmp_path)) == 50


def test_classification_of_new_tools() -> None:
    def f(tool: str, severity: str) -> Finding:
        return Finding(
            tool=tool, rule_id="r", severity=severity, path="a", line=1, message="m"
        )  # type: ignore[arg-type]

    assert classify(f("symptom", "high")) is FindingClass.PROBABLE
    assert classify(f("heuristic", "high")) is FindingClass.PROBABLE
    assert classify(f("heuristic", "medium")) is FindingClass.POTENTIAL
    assert classify(f("heuristic", "info")) is FindingClass.QUALITY


def test_words_split_identifiers_and_drop_noise() -> None:
    assert words_of("LatencyBudgetEngine and the cache_access") == [
        "latency", "budget", "engine", "cache", "access",
    ]  # fmt: skip


def test_symptom_points_at_the_best_matching_files(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "svc/BudgetEnforcer.java",
        "class X {}\n// alert threshold never checked\nvoid check() {}\n",
    )
    _write(tmp_path, "svc/Other.java", "class Other { int unrelated; }\n")
    _write(tmp_path, "web/chart.tsx", "export const Chart = () => null;\n")

    found = locate_symptom(tmp_path, "budget alert threshold is never checked")

    assert found and found[0].path == "svc/BudgetEnforcer.java" and found[0].line == 2
    assert all(f.tool == "symptom" and f.severity == "high" for f in found)
    assert "svc/Other.java" not in {f.path for f in found}


def test_symptom_with_no_usable_words_or_matches_finds_nothing(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "x = 1\n")

    assert locate_symptom(tmp_path, "it is the") == []
    assert locate_symptom(tmp_path, "zebra giraffe") == []


def test_symptom_message_is_capped(tmp_path: Path) -> None:
    _write(tmp_path, "budget.py", "budget = 1\n")

    found = locate_symptom(tmp_path, "budget " + "x" * 2000)

    assert len(found[0].message) <= 500


def test_impact_is_unknown_outside_python_and_needs_a_human() -> None:
    graph = DependencyGraph(edges=(), external_modules=())

    java = impact_of(graph, "A.java")
    py = impact_of(graph, "a.py")
    cause = RootCauseReport(
        finding="k", verdict=RootCauseVerdict.CONCLUSIVE, reason="r"
    )

    assert not java.supported and py.supported
    report = assess_feasibility(cause, java)
    assert report.verdict is Feasibility.NEEDS_HUMAN
    assert "not available for this language" in report.reasons[0]
    assert assess_feasibility(cause, py).verdict is Feasibility.FEASIBLE


def test_symptom_skips_import_lines_and_prefers_production_code(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/Engine.java",
        "import budget.alert.threshold;\nclass E {}\nvoid alertThresholdBudget() {}\n",
    )
    _write(
        tmp_path,
        "src/test/EngineTest.java",
        "void alertThresholdBudget() {}\nvoid alertThresholdBudget2() {}\n",
    )

    found = locate_symptom(tmp_path, "alert threshold budget")

    assert found[0].path == "src/Engine.java" and found[0].line == 3
