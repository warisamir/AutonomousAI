"""Shallow, isolated clone of a GitHub repository.

Design:
- ``CloneRequest`` validates its inputs once, when constructed. Every caller
  gets the same rules and an invalid request never reaches git or the store.
- ``clone_repository`` owns the filesystem layout and the clone flow. Git itself
  is run only through ``git_runner``.
- ``clone_and_checkpoint`` is the stage adapter. It records IN_PROGRESS, then
  COMPLETED or FAILED, through the ``CheckpointStore`` port.

Workspace layout: ``<workspace_root>/<thread_id>/repo``. The directory is
recreated on every clone and always checked to lie inside the root.

Repository code is never executed. A clone only fetches objects and writes files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from repo_agent.domain.identifiers import (
    is_valid_commit_sha,
    is_valid_git_ref,
    is_valid_thread_id,
    parse_full_name,
    require_https_url,
)
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.github.git_runner import GitError, build_git_env, remove_tree, run_git

DEFAULT_GIT_BASE_URL = "https://github.com"
DEFAULT_PROTOCOLS = "https"


class CloneError(RuntimeError):
    """The clone or the post-clone checks failed. Output is deliberately not included."""


@dataclass(frozen=True)
class CloneRequest:
    """A validated request to clone one repository for one workflow thread."""

    full_name: str
    thread_id: str
    workspace_root: Path
    token: SecretStr | None = field(default=None, repr=False)
    ref: str | None = None
    git_base_url: str = DEFAULT_GIT_BASE_URL
    # Escape hatch for local tests ("file"). Production stays HTTPS only.
    allowed_protocols: str = DEFAULT_PROTOCOLS

    def __post_init__(self) -> None:
        parse_full_name(self.full_name)
        if not is_valid_thread_id(self.thread_id):
            raise ValueError(
                "thread id must be 1-128 characters of letters, digits, '_', '-'"
            )
        if self.ref is not None and not is_valid_git_ref(self.ref):
            raise ValueError("ref must be a branch or tag name")
        if self.allowed_protocols == "https":
            require_https_url(self.git_base_url)


@dataclass(frozen=True)
class CloneResult:
    workspace: Path
    commit_sha: str
    ref: str | None


def clone_repository(request: CloneRequest) -> CloneResult:
    """Shallow-clone the repository into a fresh workspace and return its HEAD."""
    owner, repo = parse_full_name(request.full_name)
    target = _workspace_path(request.workspace_root, request.thread_id)

    if target.exists():
        remove_tree(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    env = build_git_env(request.token, request.allowed_protocols)
    url = f"{request.git_base_url.rstrip('/')}/{owner}/{repo}.git"
    try:
        _clone_shallow(url, target, env, request.ref)
        commit_sha = _read_head(target, env)
    except CloneError:
        remove_tree(target)
        raise
    return CloneResult(workspace=target, commit_sha=commit_sha, ref=request.ref)


def clone_and_checkpoint(store: CheckpointStore, request: CloneRequest) -> CloneResult:
    """Clone and record the outcome as checkpoints on ``REPOSITORY_CLONE``.

    The request is already validated, so a bad input raises before the first
    checkpoint is written. A crash after IN_PROGRESS is recovered by the resume
    planner, which reruns the stage.
    """
    # Payloads hold only identifiers, never local paths or credentials.
    payload: dict[str, Any] = {"repository": request.full_name, "ref": request.ref}
    stage = WorkflowStage.REPOSITORY_CLONE

    store.append(request.thread_id, stage, ExecutionStatus.IN_PROGRESS, payload=payload)
    try:
        result = clone_repository(request)
    except CloneError:
        store.append(
            request.thread_id,
            stage,
            ExecutionStatus.FAILED,
            payload={**payload, "reason": "clone_failed"},
        )
        raise

    store.append(
        request.thread_id,
        stage,
        ExecutionStatus.COMPLETED,
        payload=payload,
        commit_sha=result.commit_sha,
    )
    return result


def _workspace_path(workspace_root: Path, thread_id: str) -> Path:
    """Resolve the clone target and refuse anything outside the workspace root."""
    root = workspace_root.resolve()
    target = (root / thread_id / "repo").resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("workspace escapes the workspace root")
    return target


def _clone_shallow(
    url: str, target: Path, env: dict[str, str], ref: str | None
) -> None:
    branch_args = ["--branch", ref] if ref is not None else []
    args = [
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
        completed = run_git(args, cwd=target.parent, env=env)
    except GitError as exc:
        raise CloneError(str(exc)) from None
    if completed.returncode != 0:
        raise CloneError(f"git clone failed with exit code {completed.returncode}")


def _read_head(target: Path, env: dict[str, str]) -> str:
    try:
        completed = run_git(["rev-parse", "HEAD"], cwd=target, env=env)
    except GitError as exc:
        raise CloneError(str(exc)) from None
    commit_sha = completed.stdout.strip()
    if completed.returncode != 0 or not is_valid_commit_sha(commit_sha):
        raise CloneError("could not read the HEAD commit")
    return commit_sha
