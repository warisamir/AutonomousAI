"""Crash-recovery rules. The 'restart' tests reopen the database file to model
an application restart, rather than reusing in-memory state."""

from pathlib import Path

from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.workflow.resume import ResumeAction, plan_resume
from tests.conftest import SHA_A, SHA_B

IP = ExecutionStatus.IN_PROGRESS
DONE = ExecutionStatus.COMPLETED
FAIL = ExecutionStatus.FAILED
S = WorkflowStage

# The linear part of the workflow, in the order ALLOWED_TRANSITIONS permits.
PIPELINE = (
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
)


def _through(
    store: SQLiteCheckpointStore,
    thread: str,
    stage: WorkflowStage,
    status: ExecutionStatus = DONE,
    commit_sha: str | None = None,
) -> None:
    """Record every stage before ``stage`` as completed, then ``stage`` with ``status``."""
    for step in PIPELINE[: PIPELINE.index(stage)]:
        store.append(thread, step, DONE, commit_sha=commit_sha)
    store.append(thread, stage, status, commit_sha=commit_sha)


def test_unknown_thread_starts_new(store: SQLiteCheckpointStore) -> None:
    plan = plan_resume(store, "new-thread")
    assert plan.action is ResumeAction.START_NEW
    assert plan.next_candidates == [S.REPOSITORY_CONNECT]


def test_crash_mid_stage_reruns_that_stage_after_restart(db_path: Path) -> None:
    before_crash = SQLiteCheckpointStore(db_path)
    before_crash.append("t", S.START, DONE)
    before_crash.append("t", S.REPOSITORY_CONNECT, DONE)
    before_crash.append("t", S.REPOSITORY_CLONE, DONE, commit_sha=SHA_A)
    before_crash.append("t", S.REPOSITORY_UNDERSTANDING, IP)
    del before_crash  # worker dies here, before the stage completes

    after_restart = SQLiteCheckpointStore(db_path)
    plan = plan_resume(after_restart, "t", current_commit_sha=SHA_A)

    assert plan.action is ResumeAction.RERUN_STAGE
    assert plan.rerun_stage is S.REPOSITORY_UNDERSTANDING
    assert plan.last_sequence == 4
    assert plan.halt_reason is None


def test_completed_stage_advances_without_repeating_work(
    store: SQLiteCheckpointStore,
) -> None:
    store.append("t", S.START, DONE)
    store.append("t", S.REPOSITORY_CONNECT, DONE)
    plan = plan_resume(store, "t")

    assert plan.action is ResumeAction.ADVANCE
    assert plan.rerun_stage is None
    assert plan.next_candidates == [S.REPOSITORY_CLONE]


def test_review_stage_exposes_all_legal_branches(store: SQLiteCheckpointStore) -> None:
    _through(store, "t", S.INDEPENDENT_REVIEW)
    plan = plan_resume(store, "t")

    assert plan.action is ResumeAction.ADVANCE
    assert set(plan.next_candidates) == {
        S.ROOT_CAUSE_ANALYSIS,
        S.IMPLEMENT_FIX,
        S.VALIDATION_GATES,
    }


def test_changed_base_commit_halts_before_source_modification(
    store: SQLiteCheckpointStore,
) -> None:
    _through(store, "t", S.SOLUTION_FEASIBILITY, commit_sha=SHA_A)
    plan = plan_resume(store, "t", current_commit_sha=SHA_B)

    assert plan.action is ResumeAction.HALT
    assert plan.commit_changed is True
    assert plan.recorded_commit_sha == SHA_A
    assert plan.current_commit_sha == SHA_B
    assert plan.halt_reason is not None
    assert "re-analysis required" in plan.halt_reason


def test_changed_commit_during_analysis_is_flagged_not_halted(
    store: SQLiteCheckpointStore,
) -> None:
    store.append("t", S.START, DONE)
    store.append("t", S.REPOSITORY_CONNECT, DONE)
    store.append("t", S.REPOSITORY_CLONE, DONE, commit_sha=SHA_A)
    plan = plan_resume(store, "t", current_commit_sha=SHA_B)

    assert plan.action is ResumeAction.ADVANCE
    assert plan.commit_changed is True
    assert plan.halt_reason is None


def test_same_commit_never_halts(store: SQLiteCheckpointStore) -> None:
    _through(store, "t", S.SOLUTION_FEASIBILITY, commit_sha=SHA_A)
    plan = plan_resume(store, "t", current_commit_sha=SHA_A)

    assert plan.action is ResumeAction.ADVANCE
    assert plan.commit_changed is False


def test_failed_stage_requires_a_human_decision(store: SQLiteCheckpointStore) -> None:
    _through(store, "t", S.EXECUTE_UNIT_TESTS, status=FAIL)
    plan = plan_resume(store, "t")

    assert plan.action is ResumeAction.HALT
    assert plan.halt_reason is not None
    assert "failed" in plan.halt_reason


def test_terminal_thread_is_not_resumed(store: SQLiteCheckpointStore) -> None:
    _through(store, "t", S.COMPLETED)
    assert plan_resume(store, "t").action is ResumeAction.ALREADY_TERMINAL
