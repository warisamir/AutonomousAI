"""Read-only investigation report assembled from a thread's checkpoints.

Nothing here runs analysis or spends money; it only reads what the workflow has
already persisted. The latest COMPLETED checkpoint of each stage is used.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage


class FindingReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding: str
    classification: str
    root_cause: dict[str, Any] | None = None
    impact: dict[str, Any] | None = None
    edge_cases: dict[str, Any] | None = None
    feasibility: dict[str, Any] | None = None


class InvestigationReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    thread_id: str
    commit_sha: str | None
    stage: str
    status: str
    complete: bool
    counts: dict[str, int]
    not_investigated: int
    scan: dict[str, Any]
    findings: tuple[FindingReport, ...]


def _completed(history: list[Checkpoint]) -> dict[WorkflowStage, Checkpoint]:
    return {
        checkpoint.stage: checkpoint
        for checkpoint in history
        if checkpoint.status is ExecutionStatus.COMPLETED
    }


def build_report(history: list[Checkpoint]) -> InvestigationReport | None:
    """``None`` when the thread has no checkpoints at all."""
    if not history:
        return None
    done = _completed(history)
    last = history[-1]
    validation = done.get(WorkflowStage.FINDING_VALIDATION)
    scan = done.get(WorkflowStage.SCAN_REPOSITORY)
    classes: dict[str, str] = (
        validation.payload.get("classes", {}) if validation else {}
    )
    investigated = (
        set(validation.payload.get("investigated", [])) if validation else set()
    )

    def part(stage: WorkflowStage, key: str) -> dict[str, Any] | None:
        checkpoint = done.get(stage)
        value = checkpoint.payload.get(key) if checkpoint else None
        return value if isinstance(value, dict) else None

    findings = tuple(
        FindingReport(
            finding=key,
            classification=classes[key],
            root_cause=part(WorkflowStage.ROOT_CAUSE_ANALYSIS, key),
            impact=part(WorkflowStage.IMPACT_ANALYSIS, key),
            edge_cases=part(WorkflowStage.EDGE_CASE_INVESTIGATION, key),
            feasibility=part(WorkflowStage.SOLUTION_FEASIBILITY, key),
        )
        for key in sorted(classes)
        if key in investigated or classes[key] != "PROBABLE"
    )
    scan_summary = (
        {k: v for k, v in scan.payload.items() if k != "findings"} if scan else {}
    )
    return InvestigationReport(
        thread_id=last.thread_id,
        commit_sha=last.commit_sha,
        stage=last.stage.value,
        status=last.status.value,
        complete=WorkflowStage.SOLUTION_FEASIBILITY in done,
        counts=validation.payload.get("counts", {}) if validation else {},
        not_investigated=int(validation.payload.get("not_investigated", 0))
        if validation
        else 0,
        scan=scan_summary,
        findings=findings,
    )
