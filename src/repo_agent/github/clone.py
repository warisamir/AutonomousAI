"""Shallow, isolated clone of a GitHub repository.

Safety properties:
- Git is run with an argument list (no shell). Owner, repo, thread id, and ref
  are validated before any command runs.
- The installation token is sent as an HTTP header through environment-based
  git config. It is never written to ``.git/config`` or the remote URL.
- Only allow-listed git protocols run (``https`` by default).
- Global and system git config are ignored, and clone templates (which can
  install hooks) are disabled.
- Repository code is never executed. A clone only fetches objects and writes files.
- The workspace is ``<workspace_root>/<thread_id>/repo``. It is recreated on
  every clone and is always checked to lie inside the root.

Requires git 2.32 or newer (``GIT_CONFIG_GLOBAL``).
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from repo_agent.config import require_https_url
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage

GIT_TIMEOUT_SECONDS = 300

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_THREAD_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Only these variables reach git. Everything else (including REPO_AGENT_* secrets)
# is withheld from the child process.
_PASSTHROUGH_ENV = (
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
)


class CloneError(RuntimeError):
    """The clone or the post-clone checks failed. Output is deliberately not included."""


@dataclass(frozen=True)
class CloneResult:
    workspace: Path
    commit_sha: str
    ref: str | None


def parse_full_name(full_name: str) -> tuple[str, str]:
    """Split ``owner/name`` and reject anything that could escape a URL path."""
    owner, sep, repo = full_name.partition("/")
    valid = (
        bool(sep)
        and _NAME_RE.match(owner) is not None
        and _NAME_RE.match(repo) is not None
        and owner not in {".", ".."}
        and repo not in {".", ".."}
        and not repo.endswith(".git")
    )
    if not valid:
        raise ValueError(
            "repository must be 'owner/name' using letters, digits, '_', '.', '-'"
        )
    return owner, repo


def _validate(
    full_name: str,
    thread_id: str,
    ref: str | None,
    git_base_url: str,
    allowed_protocols: str,
) -> None:
    parse_full_name(full_name)
    if _THREAD_RE.match(thread_id) is None:
        raise ValueError(
            "thread id must be 1-128 characters of letters, digits, '_', '-'"
        )
    if ref is not None and (_REF_RE.match(ref) is None or ".." in ref):
        raise ValueError("ref must be a branch or tag name")
    if allowed_protocols == "https":
        require_https_url(git_base_url)


def build_git_env(token: SecretStr | None, allowed_protocols: str) -> dict[str, str]:
    """Environment for git: minimal, global config ignored, token in a header only."""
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


def _run_git(
    args: list[str], *, cwd: Path, env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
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
        raise CloneError("git timed out") from None
    except OSError:
        raise CloneError("git is not available") from None


def _remove_tree(path: Path) -> None:
    """Delete a tree, clearing read-only flags first (Windows marks git packs read-only).

    A missing path is not an error: git may fail before it creates the directory.
    """
    if not path.exists():
        return

    def _clear_readonly(func: Any, target: str, _exc: object) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly)
    else:
        shutil.rmtree(path, onerror=_clear_readonly)


def clone_repository(
    *,
    full_name: str,
    thread_id: str,
    workspace_root: Path,
    token: SecretStr | None = None,
    ref: str | None = None,
    git_base_url: str = "https://github.com",
    allowed_protocols: str = "https",
) -> CloneResult:
    """Shallow-clone ``full_name`` (optionally at ``ref``) into a fresh workspace.

    ``allowed_protocols`` is an escape hatch for local tests (``"file"``). The
    default keeps production to HTTPS only.
    """
    _validate(full_name, thread_id, ref, git_base_url, allowed_protocols)
    owner, repo = parse_full_name(full_name)

    root = workspace_root.resolve()
    target = (root / thread_id / "repo").resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("workspace escapes the workspace root")
    if target.exists():
        _remove_tree(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    env = build_git_env(token, allowed_protocols)
    url = f"{git_base_url.rstrip('/')}/{owner}/{repo}.git"
    branch_args = ["--branch", ref] if ref is not None else []
    clone_args = [
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--no-tags",
        "--no-recurse-submodules",
        "--template=",
        *branch_args,
        "--",
        url,
        str(target),
    ]

    try:
        clone_result = _run_git(clone_args, cwd=target.parent, env=env)
        if clone_result.returncode != 0:
            raise CloneError(
                f"git clone failed with exit code {clone_result.returncode}"
            )
        head_result = _run_git(["rev-parse", "HEAD"], cwd=target, env=env)
        head_sha = head_result.stdout.strip()
        if head_result.returncode != 0 or _SHA_RE.match(head_sha) is None:
            raise CloneError("could not read the HEAD commit")
    except CloneError:
        _remove_tree(target)
        raise

    return CloneResult(workspace=target, commit_sha=head_sha, ref=ref)


def clone_and_checkpoint(
    store: CheckpointStore,
    *,
    thread_id: str,
    full_name: str,
    workspace_root: Path,
    token: SecretStr | None = None,
    ref: str | None = None,
    git_base_url: str = "https://github.com",
    allowed_protocols: str = "https",
) -> CloneResult:
    """Clone and record the outcome as checkpoints on ``REPOSITORY_CLONE``.

    Inputs are validated before the first checkpoint is written, so a bad request
    leaves no trace. A crash after ``IN_PROGRESS`` is recovered by the resume
    planner, which reruns the stage.
    """
    _validate(full_name, thread_id, ref, git_base_url, allowed_protocols)
    # Payloads hold only identifiers, never local paths or credentials.
    payload: dict[str, Any] = {"repository": full_name, "ref": ref}
    stage = WorkflowStage.REPOSITORY_CLONE

    store.append(thread_id, stage, ExecutionStatus.IN_PROGRESS, payload=payload)
    try:
        result = clone_repository(
            full_name=full_name,
            thread_id=thread_id,
            workspace_root=workspace_root,
            token=token,
            ref=ref,
            git_base_url=git_base_url,
            allowed_protocols=allowed_protocols,
        )
    except CloneError:
        store.append(
            thread_id,
            stage,
            ExecutionStatus.FAILED,
            payload={**payload, "reason": "clone_failed"},
        )
        raise

    store.append(
        thread_id,
        stage,
        ExecutionStatus.COMPLETED,
        payload=payload,
        commit_sha=result.commit_sha,
    )
    return result
