"""Run ruff, bandit or mypy on a repository and return normalised findings.

Safety rules for untrusted repositories:
- Each tool runs as ``python -P -m <tool>``. Safe-path mode (Python 3.11+) keeps
  the repository directory off ``sys.path``, so a planted ``ruff.py`` or
  ``bandit/`` package cannot be imported. ``-I`` was not used because it also
  disables the user site-packages that hold the tools on some installs.
- Repository configuration is not read. ruff runs with ``--isolated``; mypy gets
  a neutral config file, because mypy can load plugins from repository config.
- Caches go to a scratch directory outside the repository, so nothing is written
  into it.
- The shared process rules apply: no shell, allow-listed environment, closed
  stdin, timeout.
- Source code is analysed, never executed.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from repo_agent.analysis.findings import Tool
from repo_agent.analysis.parsers import (
    ParseError,
    ParseResult,
    parse_bandit,
    parse_mypy,
    parse_ruff,
)
from repo_agent.process import ProcessError, base_env, run_process

TOOL_TIMEOUT_SECONDS = 300

# ruff, bandit and mypy exit 1 when they report problems. Any other code means
# the tool itself failed.
_FINDINGS_EXIT_CODES = frozenset({0, 1})

_PARSERS = {
    "ruff": parse_ruff,
    "bandit": parse_bandit,
    "mypy": parse_mypy,
}

# Directories bandit skips. Matches the indexer's exclusions where they overlap.
_BANDIT_EXCLUDES = ".git,.venv,venv,env,__pycache__,node_modules,build,dist"


class AnalysisError(RuntimeError):
    """A tool could not run, failed, or produced output that could not be parsed.

    Messages describe the condition only. Tool output is never included.
    """


def run_analysis(tool: Tool, root: Path) -> ParseResult:
    """Run ``tool`` over the repository at ``root`` and return normalised findings."""
    repo = root.resolve()
    if not repo.is_dir():
        raise AnalysisError("analysis root is not a directory")

    with tempfile.TemporaryDirectory(prefix="repo-agent-analysis-") as scratch_name:
        scratch = Path(scratch_name)
        argv = _build_argv(tool, scratch)
        try:
            completed = run_process(
                argv, cwd=repo, env=base_env(), timeout=TOOL_TIMEOUT_SECONDS
            )
        except ProcessError as exc:
            raise AnalysisError(f"{tool}: {exc}") from None

    if completed.returncode not in _FINDINGS_EXIT_CODES:
        raise AnalysisError(f"{tool} failed with exit code {completed.returncode}")
    try:
        return _PARSERS[tool](completed.stdout, repo)
    except ParseError as exc:
        raise AnalysisError(f"{tool}: {exc}") from None


def _build_argv(tool: Tool, scratch: Path) -> list[str]:
    """Build the argument list. Every path is either ``.`` or inside ``scratch``."""
    base = [sys.executable, "-P", "-m"]
    if tool == "ruff":
        return [
            *base,
            "ruff",
            "check",
            "--isolated",
            "--no-cache",
            "--output-format",
            "json",
            ".",
        ]
    if tool == "bandit":
        return [
            *base,
            "bandit",
            "-r",
            ".",
            "-x",
            _BANDIT_EXCLUDES,
            "-f",
            "json",
            "-q",
        ]
    neutral_config = scratch / "mypy.ini"
    neutral_config.write_text("[mypy]\n", encoding="utf-8")
    return [
        *base,
        "mypy",
        "--output",
        "json",
        "--config-file",
        str(neutral_config),
        "--cache-dir",
        str(scratch / "cache"),
        "--no-incremental",
        "--follow-imports=silent",
        ".",
    ]
