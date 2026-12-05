"""Shared process boundary: the environment allow-list and a bounded subprocess runner.

Every external program this agent starts (git today, static-analysis tools
next) goes through ``run_process``. The rules are the same for all of them:
- An argument list is passed to ``subprocess``. A shell is never used.
- Only allow-listed environment variables are inherited. Application secrets
  (``REPO_AGENT_*``) are withheld from the child.
- stdin is closed, and there is a timeout.
- The caller gets the exit code and captured text. Output is never logged here.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

DEFAULT_TIMEOUT_SECONDS = 300

# Only these variables reach child processes. Everything else, including
# REPO_AGENT_* secrets, is withheld.
PASSTHROUGH_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "USERPROFILE",
        "HOME",
        "HOMEDRIVE",
        "HOMEPATH",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
    }
)


class ProcessError(RuntimeError):
    """The program could not be started or timed out. Output is never included."""


def base_env() -> dict[str, str]:
    """The allow-listed part of the current environment."""
    return {key: value for key, value in os.environ.items() if key in PASSTHROUGH_ENV}


def run_process(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run ``args`` and return the completed process. Never raises on a non-zero exit."""
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProcessError("process timed out") from None
    except OSError:
        raise ProcessError("process could not be started") from None
