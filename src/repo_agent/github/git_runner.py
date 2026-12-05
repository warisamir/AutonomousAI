"""Process boundary for running git: the only module that starts a git process.

Everything that reaches git passes through here, so the safety rules are
enforced in one place:
- An argument list is passed to ``subprocess`` (never a shell).
- Only allow-listed environment variables are inherited. Repository secrets
  (``REPO_AGENT_*``) and the user's global git config are withheld.
- The installation token travels only as an HTTP header, through
  ``GIT_CONFIG_COUNT``/``KEY``/``VALUE``. It is never written to disk.
- Clone templates (which can install hooks) and interactive prompts are disabled.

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

GIT_TIMEOUT_SECONDS = 300

# Only these variables reach git. Everything else, including REPO_AGENT_* secrets,
# is withheld from the child process.
_PASSTHROUGH_ENV = frozenset(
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


class GitError(RuntimeError):
    """git could not be run, timed out, or returned an unusable result.

    Messages describe the condition only. Command output is never included.
    """


def build_git_env(token: SecretStr | None, allowed_protocols: str) -> dict[str, str]:
    """Return the environment for one git invocation."""
    env = {key: value for key, value in os.environ.items() if key in _PASSTHROUGH_ENV}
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
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitError("git timed out") from None
    except OSError:
        raise GitError("git is not available") from None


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
