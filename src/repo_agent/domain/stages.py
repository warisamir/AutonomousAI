"""Workflow stages, execution statuses and the legal transition table.

The transition table is the single source of truth for what the workflow may
do next. Resume and the workflow engine both rely on it, so an illegal jump
(for example IMPLEMENT_FIX before SOLUTION_FEASIBILITY) is rejected rather
than silently recorded.
"""

from __future__ import annotations

from enum import StrEnum


class WorkflowStage(StrEnum):
    START = "START"
    REPOSITORY_CONNECT = "REPOSITORY_CONNECT"
    REPOSITORY_CLONE = "REPOSITORY_CLONE"
    REPOSITORY_UNDERSTANDING = "REPOSITORY_UNDERSTANDING"
    INDEX_CODEBASE = "INDEX_CODEBASE"
    SCAN_REPOSITORY = "SCAN_REPOSITORY"
    FINDING_VALIDATION = "FINDING_VALIDATION"
    ROOT_CAUSE_ANALYSIS = "ROOT_CAUSE_ANALYSIS"
    IMPACT_ANALYSIS = "IMPACT_ANALYSIS"
    EDGE_CASE_INVESTIGATION = "EDGE_CASE_INVESTIGATION"
    SOLUTION_FEASIBILITY = "SOLUTION_FEASIBILITY"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    CREATE_BRANCH = "CREATE_BRANCH"
    IMPLEMENT_FIX = "IMPLEMENT_FIX"
    WRITE_TESTS = "WRITE_TESTS"
    EXECUTE_UNIT_TESTS = "EXECUTE_UNIT_TESTS"
    EXECUTE_INTEGRATION_TESTS = "EXECUTE_INTEGRATION_TESTS"
    EXECUTE_REGRESSION_TESTS = "EXECUTE_REGRESSION_TESTS"
    INDEPENDENT_REVIEW = "INDEPENDENT_REVIEW"
    VALIDATION_GATES = "VALIDATION_GATES"
    REPORT_BLOCKER = "REPORT_BLOCKER"
    PUSH_BRANCH = "PUSH_BRANCH"
    CREATE_PR = "CREATE_PR"
    PERSIST_REPORT = "PERSIST_REPORT"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ExecutionStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


TERMINAL_STAGES: frozenset[WorkflowStage] = frozenset(
    {
        WorkflowStage.COMPLETED,
        WorkflowStage.BLOCKED,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    }
)

# Stages that modify source code or publish to GitHub. Resuming any of these
# against a changed base commit is refused (spec §4: never blindly apply a
# patch against a changed base commit).
SOURCE_MODIFYING_STAGES: frozenset[WorkflowStage] = frozenset(
    {
        WorkflowStage.CREATE_BRANCH,
        WorkflowStage.IMPLEMENT_FIX,
        WorkflowStage.WRITE_TESTS,
        WorkflowStage.PUSH_BRANCH,
        WorkflowStage.CREATE_PR,
    }
)

_S = WorkflowStage

# Each non-terminal stage maps to the stages it may legally move to next.
# Conditional branches (human approval, review rejection, failed gates) are
# listed explicitly, so the engine can only choose among these options.
ALLOWED_TRANSITIONS: dict[WorkflowStage, frozenset[WorkflowStage]] = {
    _S.START: frozenset({_S.REPOSITORY_CONNECT}),
    _S.REPOSITORY_CONNECT: frozenset({_S.REPOSITORY_CLONE}),
    _S.REPOSITORY_CLONE: frozenset({_S.REPOSITORY_UNDERSTANDING}),
    _S.REPOSITORY_UNDERSTANDING: frozenset({_S.INDEX_CODEBASE}),
    _S.INDEX_CODEBASE: frozenset({_S.SCAN_REPOSITORY}),
    _S.SCAN_REPOSITORY: frozenset({_S.FINDING_VALIDATION}),
    _S.FINDING_VALIDATION: frozenset({_S.ROOT_CAUSE_ANALYSIS}),
    _S.ROOT_CAUSE_ANALYSIS: frozenset({_S.IMPACT_ANALYSIS}),
    _S.IMPACT_ANALYSIS: frozenset({_S.EDGE_CASE_INVESTIGATION}),
    _S.EDGE_CASE_INVESTIGATION: frozenset({_S.SOLUTION_FEASIBILITY}),
    _S.SOLUTION_FEASIBILITY: frozenset({_S.HUMAN_APPROVAL, _S.CREATE_BRANCH}),
    _S.HUMAN_APPROVAL: frozenset({_S.CREATE_BRANCH}),
    _S.CREATE_BRANCH: frozenset({_S.IMPLEMENT_FIX}),
    _S.IMPLEMENT_FIX: frozenset({_S.WRITE_TESTS}),
    _S.WRITE_TESTS: frozenset({_S.EXECUTE_UNIT_TESTS}),
    _S.EXECUTE_UNIT_TESTS: frozenset({_S.EXECUTE_INTEGRATION_TESTS}),
    _S.EXECUTE_INTEGRATION_TESTS: frozenset({_S.EXECUTE_REGRESSION_TESTS}),
    _S.EXECUTE_REGRESSION_TESTS: frozenset({_S.INDEPENDENT_REVIEW}),
    # Review may reject and send the workflow back for another pass.
    _S.INDEPENDENT_REVIEW: frozenset(
        {_S.ROOT_CAUSE_ANALYSIS, _S.IMPLEMENT_FIX, _S.VALIDATION_GATES}
    ),
    _S.VALIDATION_GATES: frozenset({_S.PUSH_BRANCH, _S.REPORT_BLOCKER}),
    _S.REPORT_BLOCKER: frozenset({_S.BLOCKED}),
    _S.PUSH_BRANCH: frozenset({_S.CREATE_PR}),
    _S.CREATE_PR: frozenset({_S.PERSIST_REPORT}),
    _S.PERSIST_REPORT: frozenset({_S.COMPLETED}),
}


class InvalidTransitionError(ValueError):
    """Raised when a stage change is not in the allow-list."""


def is_terminal(stage: WorkflowStage) -> bool:
    return stage in TERMINAL_STAGES


def allowed_next_stages(stage: WorkflowStage) -> frozenset[WorkflowStage]:
    """Stages reachable from ``stage`` in one step.

    FAILED and CANCELLED are reachable from any non-terminal stage, because any
    stage can abort. Terminal stages have no successors.
    """
    if is_terminal(stage):
        return frozenset()
    abort = frozenset({WorkflowStage.FAILED, WorkflowStage.CANCELLED})
    return ALLOWED_TRANSITIONS.get(stage, frozenset()) | abort


def validate_transition(current: WorkflowStage, target: WorkflowStage) -> None:
    """Raise InvalidTransitionError unless ``current`` -> ``target`` is legal."""
    if target not in allowed_next_stages(current):
        raise InvalidTransitionError(
            f"illegal transition {current.value} -> {target.value}"
        )


def validate_append(
    previous: tuple[WorkflowStage, ExecutionStatus] | None,
    target: WorkflowStage,
) -> None:
    """Check a checkpoint against the thread's latest checkpoint.

    - A thread's first checkpoint must be ``START``.
    - Re-recording the same stage is allowed only to finish a step that is
      ``IN_PROGRESS`` (for example ``IN_PROGRESS`` then ``COMPLETED``).
    - Any other stage must be a legal successor of the previous stage.
    """
    if previous is None:
        if target is not WorkflowStage.START:
            raise InvalidTransitionError(
                f"first checkpoint must be START, not {target.value}"
            )
        return
    previous_stage, previous_status = previous
    if target is previous_stage:
        if previous_status is ExecutionStatus.IN_PROGRESS:
            return
        raise InvalidTransitionError(
            f"{target.value} already finished; cannot record it again"
        )
    validate_transition(previous_stage, target)
