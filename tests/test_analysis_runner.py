"""Runner tests: run the real tools against a temporary repository.

Each test skips when its tool is not installed. Tests check the rules that
matter for untrusted repositories: repository config is not read, a planted
module is not imported, and findings come back with repository-relative paths.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from repo_agent.analysis import AnalysisError, run_analysis


def _has(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


needs_ruff = pytest.mark.skipif(not _has("ruff"), reason="ruff not installed")
needs_bandit = pytest.mark.skipif(not _has("bandit"), reason="bandit not installed")
needs_mypy = pytest.mark.skipif(not _has("mypy"), reason="mypy not installed")

UNUSED_IMPORT = "import os\n\n\ndef f() -> int:\n    return 1\n"


@needs_ruff
def test_ruff_reports_unused_import(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text(UNUSED_IMPORT, encoding="utf-8")
    result = run_analysis("ruff", tmp_path)
    assert [(f.rule_id, f.path, f.line) for f in result.findings] == [
        ("F401", "mod.py", 1)
    ]


@needs_ruff
def test_ruff_ignores_repository_config(tmp_path: Path) -> None:
    # The repository tries to switch the finding off. The isolated run must still see it.
    (tmp_path / "mod.py").write_text(UNUSED_IMPORT, encoding="utf-8")
    (tmp_path / "ruff.toml").write_text('[lint]\nignore = ["F401"]\n', encoding="utf-8")
    result = run_analysis("ruff", tmp_path)
    assert any(f.rule_id == "F401" for f in result.findings)


@needs_ruff
def test_clean_repository_has_no_findings(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("X = 1\n", encoding="utf-8")
    assert run_analysis("ruff", tmp_path).findings == ()


@needs_ruff
def test_ruff_does_not_write_into_repository(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("X = 1\n", encoding="utf-8")
    run_analysis("ruff", tmp_path)
    assert not (tmp_path / ".ruff_cache").exists()


@needs_ruff
def test_planted_module_is_not_imported(tmp_path: Path) -> None:
    # If the repository directory were on sys.path, this file would run and
    # write the marker. Safe-path mode must prevent that.
    marker = tmp_path / "PWNED"
    (tmp_path / "ruff.py").write_text(
        f"with open(r'{marker}', 'w') as handle:\n    handle.write('x')\n",
        encoding="utf-8",
    )
    (tmp_path / "ok.py").write_text("X = 1\n", encoding="utf-8")
    # The real ruff still runs and returns a clean result.
    assert run_analysis("ruff", tmp_path).findings == ()
    assert not marker.exists()


@needs_bandit
def test_bandit_reports_shell_true(tmp_path: Path) -> None:
    (tmp_path / "risky.py").write_text(
        "import subprocess\n\n\ndef f(cmd: str) -> None:\n"
        "    subprocess.call(cmd, shell=True)\n",
        encoding="utf-8",
    )
    result = run_analysis("bandit", tmp_path)
    rule_ids = {f.rule_id for f in result.findings}
    assert "B602" in rule_ids
    assert all(f.path == "risky.py" for f in result.findings)


@needs_bandit
def test_bandit_skips_excluded_directories(tmp_path: Path) -> None:
    venv_dir = tmp_path / ".venv" / "lib"
    venv_dir.mkdir(parents=True)
    (venv_dir / "vendored.py").write_text(
        "import subprocess\nsubprocess.call('x', shell=True)\n", encoding="utf-8"
    )
    result = run_analysis("bandit", tmp_path)
    assert all(not f.path.startswith(".venv") for f in result.findings)


@needs_mypy
def test_mypy_reports_type_error(tmp_path: Path) -> None:
    (tmp_path / "typed.py").write_text(
        'def g() -> int:\n    return "s"\n', encoding="utf-8"
    )
    result = run_analysis("mypy", tmp_path)
    assert [(f.rule_id, f.path, f.line) for f in result.findings] == [
        ("return-value", "typed.py", 2)
    ]


@needs_mypy
def test_mypy_ignores_repository_plugin_config(tmp_path: Path) -> None:
    # mypy would fail or load code if this plugin were honoured.
    (tmp_path / "mypy.ini").write_text(
        "[mypy]\nplugins = evil_plugin.py\n", encoding="utf-8"
    )
    (tmp_path / "evil_plugin.py").write_text(
        "raise SystemExit('plugin executed')\n", encoding="utf-8"
    )
    (tmp_path / "ok.py").write_text("X: int = 1\n", encoding="utf-8")
    result = run_analysis("mypy", tmp_path)
    assert result.findings == ()


def test_missing_root_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AnalysisError):
        run_analysis("ruff", tmp_path / "does-not-exist")
