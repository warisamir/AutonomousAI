import itertools

import pytest

from repo_agent.domain.stages import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STAGES,
    InvalidTransitionError,
    WorkflowStage,
    allowed_next_stages,
    validate_transition,
)

S = WorkflowStage


def test_documented_happy_path_is_legal() -> None:
    path = [
        S.START,
        S.REPOSITORY_CONNECT,
        S.REPOSITORY_CLONE,
        S.REPOSITORY_UNDERSTANDING,
        S.INDEX_CODEBASE,
        S.SCAN_REPOSITORY,
        S.FINDING_VALIDATION,
        S.ROOT_CAUSE_ANALYSIS,
        S.IMPACT_ANALYSIS,
        S.EDGE_CASE_INVESTIGATION,
        S.SOLUTION_FEASIBILITY,
        S.CREATE_BRANCH,
        S.IMPLEMENT_FIX,
        S.WRITE_TESTS,
        S.EXECUTE_UNIT_TESTS,
        S.EXECUTE_INTEGRATION_TESTS,
        S.EXECUTE_REGRESSION_TESTS,
        S.INDEPENDENT_REVIEW,
        S.VALIDATION_GATES,
        S.PUSH_BRANCH,
        S.CREATE_PR,
        S.PERSIST_REPORT,
        S.COMPLETED,
    ]
    for current, target in itertools.pairwise(path):
        validate_transition(current, target)


def test_human_approval_branch_is_legal() -> None:
    validate_transition(S.SOLUTION_FEASIBILITY, S.HUMAN_APPROVAL)
    validate_transition(S.HUMAN_APPROVAL, S.CREATE_BRANCH)


def test_review_rejection_can_return_to_analysis_or_implementation() -> None:
    validate_transition(S.INDEPENDENT_REVIEW, S.ROOT_CAUSE_ANALYSIS)
    validate_transition(S.INDEPENDENT_REVIEW, S.IMPLEMENT_FIX)


def test_failed_gate_leads_to_blocker_not_pr() -> None:
    validate_transition(S.VALIDATION_GATES, S.REPORT_BLOCKER)
    with pytest.raises(InvalidTransitionError):
        validate_transition(S.VALIDATION_GATES, S.CREATE_PR)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (S.START, S.IMPLEMENT_FIX),  # cannot modify code before analysis
        (S.SOLUTION_FEASIBILITY, S.CREATE_PR),  # cannot skip branch + tests + review
        (S.IMPLEMENT_FIX, S.COMPLETED),  # cannot complete without validation
        (S.INDEPENDENT_REVIEW, S.CREATE_PR),  # cannot publish without gates
    ],
)
def test_illegal_jumps_are_rejected(
    current: WorkflowStage, target: WorkflowStage
) -> None:
    with pytest.raises(InvalidTransitionError):
        validate_transition(current, target)


def test_terminal_stages_have_no_successors() -> None:
    for stage in TERMINAL_STAGES:
        assert allowed_next_stages(stage) == frozenset()


def test_any_non_terminal_stage_can_abort() -> None:
    for stage in ALLOWED_TRANSITIONS:
        validate_transition(stage, S.FAILED)
        validate_transition(stage, S.CANCELLED)


def test_every_transition_target_is_a_known_stage() -> None:
    known = set(WorkflowStage)
    for source, targets in ALLOWED_TRANSITIONS.items():
        assert source in known
        assert targets <= known
