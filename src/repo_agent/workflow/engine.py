"""The workflow engine: runs an ordered list of stages durably and resumably.

One place owns the rule every stage follows:

    record IN_PROGRESS -> run the step -> record COMPLETED (payload)
                                       -> or record FAILED (exception type only)

A caller describes *what* the stages do as ``Step`` objects. The engine decides
*whether and where* to run, using the resume planner (``workflow/resume.py``):

- a failed thread halts for a human decision (``WorkflowHalted``);
- a terminal thread returns its last checkpoint without running anything;
- a step whose stage already COMPLETED is skipped, so paid or slow work is never
  repeated after a crash; an interrupted stage is rerun from its start;
- when the repository commit changed, source-modifying stages are refused.

The store validates every append against the stage transition allow-list, so a
step list that skips or reorders stages fails loudly instead of being recorded.
Steps are for linear pipelines: a stage that may legitimately run twice (a
review-and-retry loop) belongs inside one step, not across steps.

Failure records carry the exception type only, never its message, because
messages can quote repository text. Nothing here interprets payloads.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.workflow.resume import ResumeAction, plan_resume


class WorkflowHalted(RuntimeError):
    """The thread cannot continue without a human decision."""


@dataclass(frozen=True)
class Step:
    stage: WorkflowStage
    produce: Callable[[], dict[str, Any]]


class WorkflowEngine:
    def __init__(self, store: CheckpointStore) -> None:
        self._store = store

    def completed_payloads(self, thread_id: str) -> dict[WorkflowStage, dict[str, Any]]:
        """Latest COMPLETED payload per stage, for steps that resume partial work."""
        return {
            checkpoint.stage: checkpoint.payload
            for checkpoint in self._store.history(thread_id)
            if checkpoint.status is ExecutionStatus.COMPLETED
        }

    def run(
        self,
        thread_id: str,
        steps: list[Step],
        *,
        commit_sha: str | None = None,
        current_commit_sha: str | None = None,
    ) -> Checkpoint:
        """Run ``steps`` in order and return the thread's latest checkpoint."""
        plan = plan_resume(self._store, thread_id, current_commit_sha)
        if plan.action is ResumeAction.HALT:
            raise WorkflowHalted(plan.halt_reason or "manual decision required")
        if plan.action is ResumeAction.ALREADY_TERMINAL:
            return self._latest(thread_id)

        finished = set(self.completed_payloads(thread_id))
        for step in steps:
            if step.stage in finished:
                continue  # done before a crash: reuse, do not repeat
            self._run_step(thread_id, step, commit_sha)
        return self._latest(thread_id)

    def _run_step(self, thread_id: str, step: Step, commit_sha: str | None) -> None:
        self._store.append(
            thread_id, step.stage, ExecutionStatus.IN_PROGRESS, commit_sha=commit_sha
        )
        try:
            payload = step.produce()
        except Exception as error:
            self._store.append(
                thread_id,
                step.stage,
                ExecutionStatus.FAILED,
                payload={"error": type(error).__name__},
                commit_sha=commit_sha,
            )
            raise
        self._store.append(
            thread_id,
            step.stage,
            ExecutionStatus.COMPLETED,
            payload=payload,
            commit_sha=commit_sha,
        )

    def _latest(self, thread_id: str) -> Checkpoint:
        latest = self._store.latest(thread_id)
        if latest is None:
            raise WorkflowHalted("thread has no checkpoints")
        return latest
