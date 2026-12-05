"""git-specific process rules, built on the shared process boundary.

The generic rules (argument lists, environment allow-list, timeout, no stdin)
live in ``repo_agent.process``. This module adds what only git needs:
- The installation token travels only as an HTTP header, through
  ``GIT_CONFIG_COUNT``/``KEY``/``VALUE``. It is never written to disk.
- The user's global and system git config is ignored.
- Clone templates (which can install hooks) and interactive prompts are disabled.
- Protocols are restricted with ``GIT_ALLOW_PROTOCOL``.

Requires git 2.32 or newer (``GIT_CONFIG_GLOBAL``).
"""

from __future__ import annotations

import base64
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from repo_agent.process import ProcessError, base_env, run_process

GIT_TIMEOUT_SECONDS = 300


class GitError(RuntimeError):
    """git could not be run, timed out, or returned an unusable result.

    Messages describe the condition only. Command output is never included.
    """


def build_git_env(token: SecretStr | None, allowed_protocols: str) -> dict[str, str]:
    """Return the environment for one git invocation."""
    env = base_env()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": allowed_protocols,
        }
    )
    if token is not None:
        credential = base64.b64encode(
            f"x-access-token:{token.get_secret_value()}".encode()
        ).decode("ascii")
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}",
            }
        )
    return env


def run_git(
    args: list[str], *, cwd: Path, env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run ``git`` with ``args``. Raises ``GitError`` if it cannot run or times out."""
    try:
        return run_process(
            ["git", *args], cwd=cwd, env=env, timeout=GIT_TIMEOUT_SECONDS
        )
    except ProcessError as exc:
        raise GitError(f"git: {exc}") from None


def remove_tree(path: Path) -> None:
    """Delete a directory tree, clearing read-only flags first.

    Windows marks git pack files read-only, which ``rmtree`` cannot delete. A
    missing path is not an error: git may fail before it creates the directory.
    """
    if not path.exists():
        return

    def _clear_readonly(func: Any, target: str, _exc: object) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    # Python 3.12 renamed the callback keyword; 3.11 still needs the old one.
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly)
    else:
        shutil.rmtree(path, onerror=_clear_readonly)
