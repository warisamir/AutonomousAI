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


# --- operational safeguards -------------------------------------------------------

TOKEN = "t" * 30


def _secured(tmp_path):  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from repo_agent.api.app import create_app
    from repo_agent.config import Settings

    settings = Settings(
        _env_file=None, database_path=tmp_path / "a.db", api_token=TOKEN
    )
    return TestClient(create_app(settings))


def test_api_routes_need_the_bearer_token_when_configured(tmp_path) -> None:  # type: ignore[no-untyped-def]
    client = _secured(tmp_path)
    path = "/api/v1/analyses/t1/timeline"

    assert client.get(path).status_code == 401
    assert (
        client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    )
    assert (
        client.get(path, headers={"Authorization": f"Bearer {TOKEN}"}).status_code
        == 404
    )
    assert client.get("/health").status_code == 200
    assert client.get("/ready").json() == {"status": "ready", "store": "up"}


def test_webhook_keeps_its_own_signature_auth(tmp_path) -> None:  # type: ignore[no-untyped-def]
    assert _secured(tmp_path).post("/api/v1/webhooks/github").status_code == 503


def test_request_ids_are_echoed_when_safe_and_replaced_when_not(tmp_path) -> None:  # type: ignore[no-untyped-def]
    client = _secured(tmp_path)

    assert (
        client.get("/health", headers={"X-Request-ID": "abc-12345678"}).headers[
            "x-request-id"
        ]
        == "abc-12345678"
    )
    replaced = client.get(
        "/health", headers={"X-Request-ID": "bad id\nforged"}
    ).headers["x-request-id"]
    assert len(replaced) == 32 and "\n" not in replaced


def test_access_log_is_json_without_secrets(tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
    import json
    import logging

    client = _secured(tmp_path)
    with caplog.at_level(logging.INFO, logger="repo_agent.access"):
        client.get(
            "/api/v1/analyses/t1/timeline?x=1",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    entry = json.loads(caplog.records[-1].getMessage())
    assert entry["status"] == 404 and entry["path"] == "/api/v1/analyses/t1/timeline"
    assert TOKEN not in caplog.text and "x=1" not in caplog.text


def test_short_tokens_and_required_but_missing_token_are_refused(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from repo_agent.api.app import create_app
    from repo_agent.config import Settings

    with pytest.raises(ValueError):
        Settings(_env_file=None, api_token="short")
    with pytest.raises(RuntimeError):
        create_app(
            Settings(
                _env_file=None, database_path=tmp_path / "b.db", api_require_token=True
            )
        )
