from fastapi.testclient import TestClient

from repo_agent.api.app import create_app
from repo_agent.config import Settings
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from tests.conftest import SHA_A


def _client(store: SQLiteCheckpointStore) -> TestClient:
    settings = Settings(database_path=store.path)
    return TestClient(create_app(settings=settings, store=store))


def test_health(store: SQLiteCheckpointStore) -> None:
    response = _client(store).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_timeline_404_for_unknown_thread(store: SQLiteCheckpointStore) -> None:
    response = _client(store).get("/api/v1/analyses/unknown/timeline")
    assert response.status_code == 404


def test_timeline_returns_checkpoints_in_order(store: SQLiteCheckpointStore) -> None:
    store.append("run-1", WorkflowStage.START, ExecutionStatus.COMPLETED)
    store.append("run-1", WorkflowStage.REPOSITORY_CONNECT, ExecutionStatus.COMPLETED)
    store.append(
        "run-1",
        WorkflowStage.REPOSITORY_CLONE,
        ExecutionStatus.COMPLETED,
        commit_sha=SHA_A,
    )

    body = _client(store).get("/api/v1/analyses/run-1/timeline").json()
    assert [checkpoint_json["sequence"] for checkpoint_json in body] == [1, 2, 3]
    assert body[2]["commit_sha"] == SHA_A
    assert body[2]["stage"] == "REPOSITORY_CLONE"


def test_invalid_thread_id_is_rejected_by_validation(
    store: SQLiteCheckpointStore,
) -> None:
    response = _client(store).get("/api/v1/analyses/bad.id%20here/timeline")
    assert response.status_code == 422


def test_resume_plan_endpoint(store: SQLiteCheckpointStore) -> None:
    store.append("run-2", WorkflowStage.START, ExecutionStatus.COMPLETED)
    store.append("run-2", WorkflowStage.REPOSITORY_CONNECT, ExecutionStatus.COMPLETED)
    store.append("run-2", WorkflowStage.REPOSITORY_CLONE, ExecutionStatus.IN_PROGRESS)
    body = _client(store).get("/api/v1/analyses/run-2/resume-plan").json()

    assert body["action"] == "RERUN_STAGE"
    assert body["rerun_stage"] == "REPOSITORY_CLONE"


def test_resume_plan_rejects_malformed_commit_sha(store: SQLiteCheckpointStore) -> None:
    response = _client(store).get(
        "/api/v1/analyses/run-2/resume-plan", params={"current_commit_sha": "xyz"}
    )
    assert response.status_code == 422
