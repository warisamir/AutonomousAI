"""Resume planning: decide where an interrupted investigation continues.

Pure decision logic over the checkpoint store. It never executes a stage; it
returns a ResumePlan that the workflow engine acts on. Keeping this separate
makes the crash-recovery rules testable without running any agent.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import (
    ALLOWED_TRANSITIONS,
    SOURCE_MODIFYING_STAGES,
    ExecutionStatus,
    WorkflowStage,
    is_terminal,
)


class ResumeAction(StrEnum):
    START_NEW = "START_NEW"
    RERUN_STAGE = "RERUN_STAGE"
    ADVANCE = "ADVANCE"
    HALT = "HALT"
    ALREADY_TERMINAL = "ALREADY_TERMINAL"


class ResumePlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    thread_id: str
    action: ResumeAction
    last_sequence: int | None = None
    last_stage: WorkflowStage | None = None
    last_status: ExecutionStatus | None = None
    # Stage to re-run from its start (set for RERUN_STAGE).
    rerun_stage: WorkflowStage | None = None
    # Legal next stages (set for ADVANCE / START_NEW). A single candidate means
    # the path is unambiguous; several mean the engine must pick by policy.
    next_candidates: list[WorkflowStage] = []
    recorded_commit_sha: str | None = None
    current_commit_sha: str | None = None
    commit_changed: bool = False
    halt_reason: str | None = None


def plan_resume(
    store: CheckpointStore,
    thread_id: str,
    current_commit_sha: str | None = None,
) -> ResumePlan:
    """Compute how ``thread_id`` should continue.

    ``current_commit_sha`` is the commit the repository is at right now. When it
    differs from the commit recorded during analysis, the plan is refused if the
    next work would modify source code; otherwise ``commit_changed`` is set so
    the caller re-validates earlier findings.
    """
    history = store.history(thread_id)
    recorded_sha = next(
        (
            checkpoint.commit_sha
            for checkpoint in reversed(history)
            if checkpoint.commit_sha is not None
        ),
        None,
    )

    if not history:
        return ResumePlan(
            thread_id=thread_id,
            action=ResumeAction.START_NEW,
            next_candidates=sorted(_forward_candidates(WorkflowStage.START)),
            current_commit_sha=current_commit_sha,
        )

    latest = history[-1]
    commit_changed = (
        current_commit_sha is not None
        and recorded_sha is not None
        and current_commit_sha != recorded_sha
    )

    base_fields = _base_fields(
        thread_id, latest, recorded_sha, current_commit_sha, commit_changed
    )

    if is_terminal(latest.stage):
        return ResumePlan(**base_fields, action=ResumeAction.ALREADY_TERMINAL)

    if latest.status is ExecutionStatus.FAILED:
        return ResumePlan(
            **base_fields,
            action=ResumeAction.HALT,
            halt_reason=f"last stage {latest.stage.value} failed; manual decision required",
        )

    if latest.status is ExecutionStatus.IN_PROGRESS:
        candidates = [latest.stage]
        stage_to_rerun: WorkflowStage | None = latest.stage
        action = ResumeAction.RERUN_STAGE
    else:
        candidates = sorted(_forward_candidates(latest.stage))
        stage_to_rerun = None
        action = ResumeAction.ADVANCE

    # Source-modifying work must never run against a base commit that changed.
    touches_source = bool(SOURCE_MODIFYING_STAGES & set(candidates))
    if commit_changed and touches_source:
        return ResumePlan(
            **base_fields,
            action=ResumeAction.HALT,
            rerun_stage=stage_to_rerun,
            next_candidates=candidates,
            halt_reason=(
                f"base commit changed from {recorded_sha} to {current_commit_sha}; "
                "re-analysis required before any source modification"
            ),
        )

    return ResumePlan(
        **base_fields,
        action=action,
        rerun_stage=stage_to_rerun,
        next_candidates=candidates,
    )


def _forward_candidates(stage: WorkflowStage) -> frozenset[WorkflowStage]:
    # Exclude abort paths: resume should continue the pipeline, not offer FAILED.
    return frozenset(ALLOWED_TRANSITIONS.get(stage, frozenset()))


def _base_fields(
    thread_id: str,
    latest: Checkpoint,
    recorded_sha: str | None,
    current_sha: str | None,
    commit_changed: bool,
) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "last_sequence": latest.sequence,
        "last_stage": latest.stage,
        "last_status": latest.status,
        "recorded_commit_sha": recorded_sha,
        "current_commit_sha": current_sha,
        "commit_changed": commit_changed,
    }
