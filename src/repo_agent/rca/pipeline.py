"""Run the RCA stages for one thread and persist each result as a checkpoint.

Stages, in order (each is written IN_PROGRESS, then COMPLETED with its report):
FINDING_VALIDATION, ROOT_CAUSE_ANALYSIS, IMPACT_ANALYSIS,
EDGE_CASE_INVESTIGATION, SOLUTION_FEASIBILITY.

The pipeline stops after feasibility. Approval, branching and fixing belong to
Phase 5, so nothing here modifies the repository or contacts GitHub.

Only PROBABLE findings are investigated, at most ``MAX_INVESTIGATED`` per run so
a checkpoint payload stays bounded. The rest are counted, not dropped silently.
If a stage raises, a FAILED checkpoint is written (exception type only, never its
message, which could quote repository text) and the error is re-raised.

Resuming: after a crash the same call continues. Stages already COMPLETED are
reused from their stored payloads (so paid reasoning is not repeated) and the
interrupted stage is rerun. A thread whose latest checkpoint is FAILED is
refused: the resume policy (``workflow/resume.py``) halts for a human decision.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from repo_agent.analysis.findings import Finding
from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.indexing.models import DependencyGraph
from repo_agent.rca.classify import FindingClass, finding_key, validate_and_classify
from repo_agent.rca.feasibility import assess_feasibility
from repo_agent.rca.impact import ImpactReport, impact_of
from repo_agent.rca.reasoning import Reasoner
from repo_agent.rca.root_cause import (
    RootCauseReport,
    investigate_edge_cases,
    investigate_root_cause,
)

MAX_INVESTIGATED = 25

_RCA_STAGES = frozenset(
    {
        WorkflowStage.FINDING_VALIDATION,
        WorkflowStage.ROOT_CAUSE_ANALYSIS,
        WorkflowStage.IMPACT_ANALYSIS,
        WorkflowStage.EDGE_CASE_INVESTIGATION,
        WorkflowStage.SOLUTION_FEASIBILITY,
    }
)


class RcaPreconditionError(RuntimeError):
    """The thread is not at a point where RCA can start."""


def run_rca(
    store: CheckpointStore,
    thread_id: str,
    root: Path,
    findings: list[Finding],
    graph: DependencyGraph,
    reasoner: Reasoner,
) -> Checkpoint:
    """Run every RCA stage and return the final (SOLUTION_FEASIBILITY) checkpoint."""
    latest = store.latest(thread_id)
    history = store.history(thread_id)
    if latest is None or latest.status is ExecutionStatus.FAILED:
        raise RcaPreconditionError(
            "RCA needs a thread that is not failed; a failed stage needs a human decision"
        )
    resumable = latest.stage in _RCA_STAGES or (
        latest.stage is WorkflowStage.SCAN_REPOSITORY
        and latest.status is ExecutionStatus.COMPLETED
    )
    if not resumable:
        raise RcaPreconditionError(
            "RCA needs a completed SCAN_REPOSITORY checkpoint as the latest state"
        )
    commit_sha = latest.commit_sha
    # Latest COMPLETED payload per RCA stage (a rerun after a crash is unambiguous
    # because stages are linear and each completes at most once).
    stored: dict[WorkflowStage, dict[str, Any]] = {
        checkpoint.stage: checkpoint.payload
        for checkpoint in history
        if checkpoint.stage in _RCA_STAGES
        and checkpoint.status is ExecutionStatus.COMPLETED
    }
    if WorkflowStage.SOLUTION_FEASIBILITY in stored:
        return next(
            checkpoint
            for checkpoint in reversed(history)
            if checkpoint.stage is WorkflowStage.SOLUTION_FEASIBILITY
            and checkpoint.status is ExecutionStatus.COMPLETED
        )

    classes: dict[str, FindingClass] = {}
    by_key: dict[str, Finding] = {}
    for finding in findings:
        key = finding_key(finding)
        by_key[key] = finding
        classes[key] = validate_and_classify(finding, root)
    # Problems the user reported come first, so the investigation cap never
    # crowds them out with automatic findings.
    actionable = sorted(
        (key for key, value in classes.items() if value is FindingClass.PROBABLE),
        key=lambda key: (not key.startswith("symptom:"), key),
    )
    selected = actionable[:MAX_INVESTIGATED]

    validation_done = stored.get(WorkflowStage.FINDING_VALIDATION)
    if validation_done is not None:
        # Resume: the earlier selection is authoritative, not a fresh one.
        selected = [key for key in validation_done["investigated"] if key in by_key]

    root_causes: dict[str, RootCauseReport] = {}
    if WorkflowStage.ROOT_CAUSE_ANALYSIS in stored:
        root_causes = {
            key: RootCauseReport.model_validate(value)
            for key, value in stored[WorkflowStage.ROOT_CAUSE_ANALYSIS].items()
        }

    def validation() -> dict[str, Any]:
        counts = {member.value: 0 for member in FindingClass}
        for value in classes.values():
            counts[value.value] += 1
        return {
            "classes": {key: value.value for key, value in sorted(classes.items())},
            "counts": counts,
            "investigated": selected,
            "not_investigated": len(actionable) - len(selected),
        }

    def root_cause() -> dict[str, Any]:
        for key in selected:
            root_causes[key] = investigate_root_cause(by_key[key], root, reasoner)
        return {
            key: report.model_dump(mode="json") for key, report in root_causes.items()
        }

    impacts: dict[str, ImpactReport] = {}
    if WorkflowStage.IMPACT_ANALYSIS in stored:
        impacts = {
            key: ImpactReport.model_validate(value)
            for key, value in stored[WorkflowStage.IMPACT_ANALYSIS].items()
        }

    def impact() -> dict[str, Any]:
        for key in selected:
            impacts[key] = impact_of(graph, by_key[key].path)
        return {key: report.model_dump(mode="json") for key, report in impacts.items()}

    def edge_cases() -> dict[str, Any]:
        return {
            key: investigate_edge_cases(by_key[key], root, reasoner).model_dump(
                mode="json"
            )
            for key in selected
        }

    def feasibility() -> dict[str, Any]:
        return {
            key: assess_feasibility(root_causes[key], impacts[key]).model_dump(
                mode="json"
            )
            for key in selected
        }

    steps: list[tuple[WorkflowStage, Callable[[], dict[str, Any]]]] = [
        (WorkflowStage.FINDING_VALIDATION, validation),
        (WorkflowStage.ROOT_CAUSE_ANALYSIS, root_cause),
        (WorkflowStage.IMPACT_ANALYSIS, impact),
        (WorkflowStage.EDGE_CASE_INVESTIGATION, edge_cases),
        (WorkflowStage.SOLUTION_FEASIBILITY, feasibility),
    ]
    done = latest
    for stage, produce in steps:
        if stage in stored:
            continue  # finished before a crash: reuse, do not repeat or re-pay
        store.append(
            thread_id, stage, ExecutionStatus.IN_PROGRESS, commit_sha=commit_sha
        )
        try:
            payload = produce()
        except Exception as error:
            store.append(
                thread_id,
                stage,
                ExecutionStatus.FAILED,
                payload={"error": type(error).__name__},
                commit_sha=commit_sha,
            )
            raise
        done = store.append(
            thread_id,
            stage,
            ExecutionStatus.COMPLETED,
            payload=payload,
            commit_sha=commit_sha,
        )
    return done
