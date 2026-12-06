"""create_app backend selection and the PostgreSQL delivery log.

Runs only against a real database (REPO_AGENT_TEST_POSTGRES_URL), like
test_postgres_checkpoints.py. The backend-selection tests for SQLite live here
too because they assert the contrast.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr

from repo_agent.api.app import create_app
from repo_agent.config import Settings
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.persistence.postgres_checkpoints import PostgresCheckpointStore
from repo_agent.persistence.postgres_deliveries import PostgresDeliveryLog
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.persistence.webhook_deliveries import DeliveryLog

ROOT = Path(__file__).resolve().parent.parent
DSN = os.environ.get("REPO_AGENT_TEST_POSTGRES_URL", "")
SECRET = "test-secret"
PATH = "/api/v1/webhooks/github"

needs_postgres = pytest.mark.skipif(
    not DSN, reason="REPO_AGENT_TEST_POSTGRES_URL is not set"
)


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    # migrations/env.py reads the URL through Settings. Restore the variable
    # afterwards so it cannot leak into tests that expect the SQLite default.
    previous = os.environ.get("REPO_AGENT_DATABASE_URL")
    os.environ["REPO_AGENT_DATABASE_URL"] = DSN
    try:
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        command.upgrade(config, "head")
        yield
    finally:
        if previous is None:
            os.environ.pop("REPO_AGENT_DATABASE_URL", None)
        else:
            os.environ["REPO_AGENT_DATABASE_URL"] = previous


@pytest.fixture
def clean(migrated_database: None) -> None:
    with psycopg.connect(DSN) as connection:
        connection.execute("TRUNCATE agent_checkpoints, webhook_deliveries")


def _settings(**overrides: object) -> Settings:
    return Settings(github_webhook_secret=SecretStr(SECRET), **overrides)  # type: ignore[arg-type]


def _post(client: TestClient, delivery: str) -> int:
    body = json.dumps({"action": "opened"}).encode()
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    response = client.post(
        PATH,
        content=body,
        headers={
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": f"sha256={digest}",
            "Content-Type": "application/json",
        },
    )
    return response.status_code


def test_sqlite_is_used_when_no_database_url(tmp_path: Path) -> None:
    app = create_app(_settings(database_path=tmp_path / "agent.db", database_url=None))

    assert isinstance(app.state.store, SQLiteCheckpointStore)
    assert isinstance(app.state.deliveries, DeliveryLog)


def test_postgres_is_used_when_database_url_is_set(tmp_path: Path) -> None:
    # Adapters connect per operation, so building the app needs no live database.
    app = create_app(
        _settings(
            database_path=tmp_path / "unused.db",
            database_url=SecretStr("postgresql://u:p@localhost:1/db"),
        )
    )

    assert isinstance(app.state.store, PostgresCheckpointStore)
    assert isinstance(app.state.deliveries, PostgresDeliveryLog)
    assert not (tmp_path / "unused.db").exists()


@needs_postgres
def test_delivery_recorded_once(clean: None) -> None:
    log = PostgresDeliveryLog(DSN)

    assert log.record("d-1", "push") is True
    assert log.record("d-1", "push") is False
    assert log.record("d-2", "push") is True


@needs_postgres
def test_concurrent_duplicates_have_one_winner(clean: None) -> None:
    log = PostgresDeliveryLog(DSN)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: log.record("race", "push"), range(32)))

    assert results.count(True) == 1


@needs_postgres
def test_only_id_event_and_time_are_stored(clean: None) -> None:
    PostgresDeliveryLog(DSN).record("d-cols", "issues")

    with psycopg.connect(DSN) as connection:
        columns = [
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'webhook_deliveries' ORDER BY column_name"
            )
        ]
    assert columns == ["delivery_id", "event", "received_at"]


@needs_postgres
def test_webhook_dedup_survives_app_restart(clean: None) -> None:
    settings = _settings(database_url=SecretStr(DSN))

    first = TestClient(create_app(settings=settings))
    assert _post(first, "d-restart") == 202

    second = TestClient(create_app(settings=settings))  # fresh app, same database
    assert _post(second, "d-restart") == 200


@needs_postgres
def test_timeline_reads_from_postgres(clean: None) -> None:
    PostgresCheckpointStore(DSN).append(
        "thread-pg", WorkflowStage.START, ExecutionStatus.COMPLETED
    )
    client = TestClient(create_app(settings=_settings(database_url=SecretStr(DSN))))

    response = client.get("/api/v1/analyses/thread-pg/timeline")

    assert response.status_code == 200
    assert [item["stage"] for item in response.json()] == ["START"]


def test_empty_database_url_means_sqlite(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from repo_agent.config import Settings

    monkeypatch.setenv("REPO_AGENT_DATABASE_URL", "")

    assert Settings(_env_file=None).database_url is None
