from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from repo_agent.domain.stages import (
    ExecutionStatus,
    InvalidTransitionError,
    WorkflowStage,
)
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.workflow.engine import Step, WorkflowEngine, WorkflowHalted

S = WorkflowStage
SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.fixture
def store(tmp_path: Path) -> SQLiteCheckpointStore:
    store = SQLiteCheckpointStore(tmp_path / "e.db")
    store.append("t1", S.START, ExecutionStatus.COMPLETED, commit_sha=SHA_A)
    store.append("t1", S.REPOSITORY_CONNECT, ExecutionStatus.COMPLETED)
    store.append("t1", S.REPOSITORY_CLONE, ExecutionStatus.COMPLETED, commit_sha=SHA_A)
    return store


class Recorder:
    def __init__(self) -> None:
        self.ran: list[str] = []

    def step(self, stage: WorkflowStage, payload: dict[str, Any] | None = None) -> Step:
        def produce() -> dict[str, Any]:
            self.ran.append(stage.value)
            return payload or {"stage": stage.value}

        return Step(stage, produce)


def _steps(rec: Recorder) -> list[Step]:
    return [
        rec.step(S.REPOSITORY_UNDERSTANDING),
        rec.step(S.INDEX_CODEBASE),
        rec.step(S.SCAN_REPOSITORY),
    ]


def test_runs_each_step_as_in_progress_then_completed(
    store: SQLiteCheckpointStore,
) -> None:
    rec = Recorder()

    last = WorkflowEngine(store).run("t1", _steps(rec), commit_sha=SHA_A)

    assert rec.ran == ["REPOSITORY_UNDERSTANDING", "INDEX_CODEBASE", "SCAN_REPOSITORY"]
    assert last.stage is S.SCAN_REPOSITORY and last.status is ExecutionStatus.COMPLETED
    tail = [(c.stage.value, c.status.value) for c in store.history("t1")][3:]
    assert tail[:2] == [
        ("REPOSITORY_UNDERSTANDING", "IN_PROGRESS"),
        ("REPOSITORY_UNDERSTANDING", "COMPLETED"),
    ]
    assert all(c.commit_sha == SHA_A for c in store.history("t1")[3:])


def _boom() -> dict[str, Any]:
    raise RuntimeError("secret detail " + "sk-" + "ant-" + "api03-" + "Pp1Qq2Rr" * 4)


def test_failure_records_the_exception_type_only_and_halts_resume(
    store: SQLiteCheckpointStore,
) -> None:
    engine = WorkflowEngine(store)

    with pytest.raises(RuntimeError):
        engine.run("t1", [Step(S.REPOSITORY_UNDERSTANDING, _boom)])

    last = store.latest("t1")
    assert last is not None and last.status is ExecutionStatus.FAILED
    assert last.payload == {"error": "RuntimeError"}
    assert "api03" not in last.model_dump_json()
    with pytest.raises(WorkflowHalted):
        engine.run("t1", [Step(S.REPOSITORY_UNDERSTANDING, dict)])


def test_an_interrupted_stage_is_rerun_and_finished_ones_are_skipped(
    store: SQLiteCheckpointStore,
) -> None:
    store.append(
        "t1", S.REPOSITORY_UNDERSTANDING, ExecutionStatus.COMPLETED, payload={"kept": 1}
    )
    store.append("t1", S.INDEX_CODEBASE, ExecutionStatus.IN_PROGRESS)  # crash here
    rec = Recorder()

    last = WorkflowEngine(store).run("t1", _steps(rec))

    assert rec.ran == ["INDEX_CODEBASE", "SCAN_REPOSITORY"]
    assert last.stage is S.SCAN_REPOSITORY
    assert WorkflowEngine(store).completed_payloads("t1")[
        S.REPOSITORY_UNDERSTANDING
    ] == {"kept": 1}


def test_a_finished_thread_is_returned_without_running_anything(
    store: SQLiteCheckpointStore,
) -> None:
    for stage in (S.CANCELLED,):
        store.append("t1", stage, ExecutionStatus.COMPLETED)
    rec = Recorder()

    last = WorkflowEngine(store).run("t1", _steps(rec))

    assert rec.ran == [] and last.stage is S.CANCELLED


def test_out_of_order_steps_are_rejected_by_the_transition_table(
    store: SQLiteCheckpointStore,
) -> None:
    rec = Recorder()

    with pytest.raises(InvalidTransitionError):
        WorkflowEngine(store).run("t1", [rec.step(S.SCAN_REPOSITORY)])

    assert rec.ran == []


def test_a_changed_commit_blocks_source_modifying_stages(
    store: SQLiteCheckpointStore,
) -> None:
    for stage in (
        S.REPOSITORY_UNDERSTANDING, S.INDEX_CODEBASE, S.SCAN_REPOSITORY, S.FINDING_VALIDATION,
        S.ROOT_CAUSE_ANALYSIS, S.IMPACT_ANALYSIS, S.EDGE_CASE_INVESTIGATION, S.SOLUTION_FEASIBILITY,
    ):  # fmt: skip
        store.append("t1", stage, ExecutionStatus.COMPLETED, commit_sha=SHA_A)
    rec = Recorder()

    with pytest.raises(WorkflowHalted, match="base commit changed"):
        WorkflowEngine(store).run(
            "t1", [rec.step(S.CREATE_BRANCH)], current_commit_sha=SHA_B
        )

    assert rec.ran == []
