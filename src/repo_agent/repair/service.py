"""Phase 5 orchestration: from a FEASIBLE finding to a validated fix branch.

Reads what the investigation stored (finding, cause, evidence, feasibility),
makes a throwaway workspace, runs the bounded fix loop, then records the stage
chain CREATE_BRANCH .. VALIDATION_GATES. A fix that passes every gate stays at
VALIDATION_GATES, ready for a human to publish (Phase 6). Anything else ends
REPORT_BLOCKER -> BLOCKED with the reasons. Nothing is pushed here.

Only Python findings are fixed: the test sandbox runs pytest. Other languages
get a root cause, not a patch.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from repo_agent.analysis.findings import Finding
from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore, SandboxRunner
from repo_agent.domain.sandbox import SandboxLimits
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.rca.evidence import Evidence
from repo_agent.repair.loop import FixOutcome, attempt_fixes
from repo_agent.repair.ports import FixProposer, FixRequest, PatchReviewer
from repo_agent.repair.records import FixRecord
from repo_agent.repair.workspace import prepare_workspace

_S = WorkflowStage


class RepairPreconditionError(RuntimeError):
    """The thread or finding is not eligible for an automated fix."""


def run_repair(
    store: CheckpointStore,
    thread_id: str,
    finding_key: str,
    source_root: Path,
    workspace_root: Path,
    proposer: FixProposer,
    reviewer: PatchReviewer,
    sandbox: SandboxRunner,
    limits: SandboxLimits,
    author: tuple[str, str],
) -> FixRecord:
    request, commit_sha = _load_request(store, thread_id, finding_key)
    if not request.finding.path.endswith(".py"):
        raise RepairPreconditionError("automated fixes support Python files only")

    try:
        workspace = prepare_workspace(
            source_root, workspace_root / thread_id, author[0], author[1]
        )
        outcome = attempt_fixes(
            workspace, thread_id, request, proposer, reviewer, sandbox, limits
        )
    except Exception as error:
        # Exception type only: its message could quote repository text.
        store.append(
            thread_id,
            WorkflowStage.FAILED,
            ExecutionStatus.FAILED,
            payload={"error": type(error).__name__},
            commit_sha=commit_sha,
        )
        raise
    record = _record(finding_key, request, outcome)
    _write_chain(store, thread_id, commit_sha, outcome, record)
    return record


def _load_request(
    store: CheckpointStore, thread_id: str, key: str
) -> tuple[FixRequest, str | None]:
    history = store.history(thread_id)
    latest = history[-1] if history else None
    if (
        latest is None
        or latest.stage is not _S.SOLUTION_FEASIBILITY
        or latest.status is not ExecutionStatus.COMPLETED
    ):
        raise RepairPreconditionError(
            "repair needs a thread whose latest state is a completed SOLUTION_FEASIBILITY"
        )
    done = _completed(history)
    feasibility = done[_S.SOLUTION_FEASIBILITY].payload.get(key)
    if not isinstance(feasibility, dict) or feasibility.get("verdict") != "FEASIBLE":
        raise RepairPreconditionError("this finding is not marked FEASIBLE")
    cause = done[_S.ROOT_CAUSE_ANALYSIS].payload.get(key)
    if not isinstance(cause, dict) or cause.get("verdict") != "CONCLUSIVE":
        raise RepairPreconditionError("this finding has no conclusive root cause")
    scan = done.get(_S.SCAN_REPOSITORY)
    stored = next(
        (
            item
            for item in (scan.payload.get("findings", []) if scan else [])
            if _key_of(item) == key
        ),
        None,
    )
    if stored is None:
        raise RepairPreconditionError("the finding is not in the stored scan")
    finding = Finding.model_validate({**stored, "message": "see root cause"})
    evidence = tuple(
        Evidence.model_validate(item) for item in cause.get("evidence", [])
    )
    request = FixRequest(
        finding=finding, cause=str(cause.get("cause") or ""), evidence=evidence
    )
    return request, latest.commit_sha


def _key_of(item: dict[str, Any]) -> str:
    return f"{item.get('tool')}:{item.get('rule_id')}:{item.get('path')}:{item.get('line')}"


def _completed(history: list[Checkpoint]) -> dict[WorkflowStage, Checkpoint]:
    return {c.stage: c for c in history if c.status is ExecutionStatus.COMPLETED}


def _record(key: str, request: FixRequest, outcome: FixOutcome) -> FixRecord:
    last = outcome.attempts[-1] if outcome.attempts else None
    tests = ""
    if outcome.regression is not None and outcome.unit is not None:
        tests = (
            f"new tests: {outcome.unit.passed} passed; full suite: "
            f"{outcome.regression.passed} passed, {outcome.regression.failed} failed"
        )
    return FixRecord(
        ready=outcome.ready,
        finding=key,
        cause=request.cause,
        evidence=request.evidence,
        branch=outcome.branch,
        commit=outcome.commit,
        base_sha=outcome.base_sha,
        files=last.files if outcome.ready and last else (),
        tests_summary=tests,
        review_concerns=outcome.review.concerns if outcome.review else (),
        reasons=outcome.reasons,
    )


def _write_chain(
    store: CheckpointStore,
    thread_id: str,
    commit_sha: str | None,
    outcome: FixOutcome,
    record: FixRecord,
) -> None:
    reached = outcome.ready
    not_reached: dict[str, Any] = {"reached": False}
    stages: list[tuple[WorkflowStage, dict[str, Any]]] = [
        (
            _S.CREATE_BRANCH,
            {"branch": outcome.branch, "base": outcome.base_sha}
            if reached
            else not_reached,
        ),
        (
            _S.IMPLEMENT_FIX,
            {"attempts": [a.model_dump(mode="json") for a in outcome.attempts]},
        ),
        (
            _S.WRITE_TESTS,
            {"test_files": list(outcome.test_files)} if reached else not_reached,
        ),
        (
            _S.EXECUTE_UNIT_TESTS,
            outcome.unit.model_dump(mode="json", exclude={"excerpt"})
            if outcome.unit
            else not_reached,
        ),
        (_S.EXECUTE_INTEGRATION_TESTS, {"skipped": "no separate integration suite"}),
        (
            _S.EXECUTE_REGRESSION_TESTS,
            outcome.regression.model_dump(mode="json", exclude={"excerpt"})
            if outcome.regression
            else not_reached,
        ),
        (
            _S.INDEPENDENT_REVIEW,
            outcome.review.model_dump(mode="json") if outcome.review else not_reached,
        ),
        (_S.VALIDATION_GATES, record.model_dump(mode="json")),
    ]
    for stage, payload in stages:
        store.append(
            thread_id, stage, ExecutionStatus.IN_PROGRESS, commit_sha=commit_sha
        )
        store.append(
            thread_id,
            stage,
            ExecutionStatus.COMPLETED,
            payload=payload,
            commit_sha=commit_sha,
        )
    if not outcome.ready:
        for stage, payload in (
            (_S.REPORT_BLOCKER, {"reasons": list(outcome.reasons)}),
            (_S.BLOCKED, {"reasons": list(outcome.reasons)}),
        ):
            store.append(
                thread_id,
                stage,
                ExecutionStatus.COMPLETED,
                payload=payload,
                commit_sha=commit_sha,
            )
