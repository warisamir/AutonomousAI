"""Phase 6: publish a validated fix as a draft pull request, with a human's say-so.

Nothing here runs unless ``approved`` is true. Even then the thread must have a
COMPLETED ``VALIDATION_GATES`` checkpoint whose record says ``ready``, and the
branch in the local workspace must still point at the commit that was validated
(so a branch changed after review is never published).

Stages: PUSH_BRANCH, CREATE_PR, PERSIST_REPORT, COMPLETED. Each is recorded, and
a repeat call resumes after the last finished stage, so a crash can neither push
twice nor open a second pull request. A failure records the exception type only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.github.auth import TokenSource
from repo_agent.github.git_runner import build_git_env, run_git
from repo_agent.github.pull_requests import (
    DEFAULT_GIT_BASE_URL,
    PullRequestClient,
    PullRequestInfo,
    push_fix_branch,
    require_fix_branch,
)
from repo_agent.repair.pr_body import render_pull_request
from repo_agent.repair.records import FixRecord


class PublishError(RuntimeError):
    """The fix cannot be published. Messages never include remote output."""


class ApprovalRequired(PublishError):
    """Publishing needs an explicit human approval."""


def publish_fix(
    store: CheckpointStore,
    thread_id: str,
    workspace: Path,
    full_name: str,
    base_branch: str,
    token_source: TokenSource,
    pull_requests: PullRequestClient,
    *,
    approved: bool,
    git_base_url: str = DEFAULT_GIT_BASE_URL,
    allowed_protocols: str = "https",
) -> PullRequestInfo:
    if not approved:
        raise ApprovalRequired("publishing needs explicit approval")
    history = store.history(thread_id)
    latest = history[-1] if history else None
    if latest is None or latest.status is ExecutionStatus.FAILED:
        raise PublishError("a failed or empty thread needs a human decision")

    done = {
        checkpoint.stage: checkpoint
        for checkpoint in history
        if checkpoint.status is ExecutionStatus.COMPLETED
    }
    gates = done.get(WorkflowStage.VALIDATION_GATES)
    if gates is None:
        raise PublishError("no validated fix on this thread")
    record = FixRecord.from_payload(gates.payload)
    if not record.ready or record.branch is None or record.commit is None:
        raise PublishError("the fix did not pass its validation gates")
    require_fix_branch(record.branch)

    sha = gates.commit_sha

    if WorkflowStage.PUSH_BRANCH not in done:
        _require_untouched_branch(workspace, record.branch, record.commit)
        _stage(
            store,
            thread_id,
            WorkflowStage.PUSH_BRANCH,
            sha,
            lambda: _push(
                workspace,
                full_name,
                record,
                token_source,
                git_base_url,
                allowed_protocols,
            ),
        )

    def open_pull_request() -> dict[str, Any]:
        draft = render_pull_request(record)
        assert record.branch is not None  # checked above
        info = pull_requests.create_draft(
            full_name, record.branch, base_branch, draft.title, draft.body
        )
        return info.model_dump(mode="json")

    existing = done.get(WorkflowStage.CREATE_PR)
    created = (
        existing.payload
        if existing is not None
        else _stage(store, thread_id, WorkflowStage.CREATE_PR, sha, open_pull_request)
    )
    info = PullRequestInfo.model_validate(created)
    if WorkflowStage.PERSIST_REPORT not in done:
        _stage(
            store,
            thread_id,
            WorkflowStage.PERSIST_REPORT,
            sha,
            lambda: {"pull_request": info.url, "branch": record.branch},
        )
    if WorkflowStage.COMPLETED not in done:
        store.append(
            thread_id,
            WorkflowStage.COMPLETED,
            ExecutionStatus.COMPLETED,
            payload={"pull_request": info.url},
            commit_sha=sha,
        )
    return info


def _push(
    workspace: Path,
    full_name: str,
    record: FixRecord,
    token_source: TokenSource,
    git_base_url: str,
    allowed_protocols: str,
) -> dict[str, Any]:
    assert record.branch is not None and record.commit is not None
    push_fix_branch(
        workspace,
        full_name,
        record.branch,
        token_source,
        git_base_url=git_base_url,
        allowed_protocols=allowed_protocols,
    )
    return {"branch": record.branch, "commit": record.commit, "approved": True}


def _stage(
    store: CheckpointStore,
    thread_id: str,
    stage: WorkflowStage,
    commit_sha: str | None,
    produce: Any,
) -> dict[str, Any]:
    store.append(thread_id, stage, ExecutionStatus.IN_PROGRESS, commit_sha=commit_sha)
    try:
        payload: dict[str, Any] = produce()
    except Exception as error:
        store.append(
            thread_id,
            stage,
            ExecutionStatus.FAILED,
            payload={"error": type(error).__name__},
            commit_sha=commit_sha,
        )
        raise
    store.append(
        thread_id,
        stage,
        ExecutionStatus.COMPLETED,
        payload=payload,
        commit_sha=commit_sha,
    )
    return payload


def _require_untouched_branch(workspace: Path, branch: str, commit: str) -> None:
    done = run_git(
        ["rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
        cwd=workspace,
        env=build_git_env(None, "file"),
    )
    if done.returncode != 0 or done.stdout.strip() != commit:
        raise PublishError("the branch no longer matches the validated commit")
