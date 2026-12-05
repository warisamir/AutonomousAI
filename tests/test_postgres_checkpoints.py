"""PostgreSQL adapter tests. They run only against a real database.

Set REPO_AGENT_TEST_POSTGRES_URL to a disposable database, for example the
Compose postgres service. Without it every test here is skipped, so the rest of
the suite still runs on a machine with no Docker. The tests apply the Alembic
migrations to that database and truncate the table before each test.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pydantic
import pytest
from alembic import command
from alembic.config import Config

from repo_agent.domain.stages import (
    ExecutionStatus,
    InvalidTransitionError,
    WorkflowStage,
)
from repo_agent.persistence.postgres_checkpoints import PostgresCheckpointStore
from tests.conftest import SHA_A

IP = ExecutionStatus.IN_PROGRESS
DONE = ExecutionStatus.COMPLETED
ROOT = Path(__file__).resolve().parent.parent

DSN = os.environ.get("REPO_AGENT_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(
    not DSN, reason="REPO_AGENT_TEST_POSTGRES_URL is not set"
)


def _alembic_config() -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


@pytest.fixture(scope="module", autouse=True)
def migrated_database() -> Iterator[None]:
    if not DSN:
        yield
        return
    # migrations/env.py reads the URL from the environment, through Settings.
    os.environ["REPO_AGENT_DATABASE_URL"] = DSN
    command.upgrade(_alembic_config(), "head")
    yield


@pytest.fixture
def store() -> PostgresCheckpointStore:
    with psycopg.connect(DSN) as connection:
        connection.execute("TRUNCATE agent_checkpoints RESTART IDENTITY")
    return PostgresCheckpointStore(DSN)


def test_sequences_are_per_thread_and_contiguous(
    store: PostgresCheckpointStore,
) -> None:
    a1 = store.append("thread-a", WorkflowStage.START, DONE)
    a2 = store.append("thread-a", WorkflowStage.REPOSITORY_CONNECT, DONE)
    b1 = store.append("thread-b", WorkflowStage.START, DONE)

    assert (a1.sequence, a2.sequence, b1.sequence) == (1, 2, 1)


def test_history_is_ordered_and_latest_is_last(store: PostgresCheckpointStore) -> None:
    store.append("t", WorkflowStage.START, DONE)
    store.append("t", WorkflowStage.REPOSITORY_CONNECT, IP)

    history = store.history("t")
    assert [checkpoint.sequence for checkpoint in history] == [1, 2]
    assert store.latest("t") == history[-1]
    assert store.latest("missing") is None
    assert store.history("missing") == []


def test_payload_and_commit_sha_round_trip(store: PostgresCheckpointStore) -> None:
    payload = {"files_indexed": 42, "languages": ["python", "java"]}
    store.append("t", WorkflowStage.START, DONE)
    store.append("t", WorkflowStage.REPOSITORY_CONNECT, DONE)
    written = store.append(
        "t", WorkflowStage.REPOSITORY_CLONE, DONE, payload=payload, commit_sha=SHA_A
    )
    read_back = store.latest("t")

    assert read_back is not None
    assert read_back.payload == payload
    assert read_back.commit_sha == SHA_A
    assert read_back.created_at.tzinfo is not None
    assert read_back.created_at == written.created_at


def test_state_survives_a_new_store_instance(store: PostgresCheckpointStore) -> None:
    store.append("t", WorkflowStage.START, DONE)
    store.append("t", WorkflowStage.REPOSITORY_CONNECT, IP, payload={"step": "clone"})
    del store  # simulate the process ending

    reopened = PostgresCheckpointStore(DSN)
    latest = reopened.latest("t")
    assert latest is not None
    assert latest.stage is WorkflowStage.REPOSITORY_CONNECT
    assert latest.status is IP
    assert latest.payload == {"step": "clone"}
    assert reopened.append("t", WorkflowStage.REPOSITORY_CONNECT, DONE).sequence == 3


def test_invalid_payload_is_rejected_and_nothing_is_written(
    store: PostgresCheckpointStore,
) -> None:
    with pytest.raises(pydantic.ValidationError, match="JSON-serialisable"):
        store.append("t", WorkflowStage.START, DONE, payload={"bad": object()})
    assert store.history("t") == []


def test_invalid_commit_sha_is_rejected_and_nothing_is_written(
    store: PostgresCheckpointStore,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        store.append("t", WorkflowStage.START, DONE, commit_sha="not-a-sha")
    assert store.history("t") == []


def test_first_checkpoint_must_be_start(store: PostgresCheckpointStore) -> None:
    with pytest.raises(InvalidTransitionError):
        store.append("t", WorkflowStage.REPOSITORY_CLONE, DONE)
    assert store.history("t") == []


def test_illegal_jump_is_rejected_and_nothing_is_written(
    store: PostgresCheckpointStore,
) -> None:
    store.append("t", WorkflowStage.START, DONE)
    with pytest.raises(InvalidTransitionError):
        store.append("t", WorkflowStage.REPOSITORY_CLONE, DONE)
    assert [checkpoint.stage for checkpoint in store.history("t")] == [
        WorkflowStage.START
    ]


def test_finished_step_cannot_be_recorded_again(
    store: PostgresCheckpointStore,
) -> None:
    store.append("t", WorkflowStage.START, DONE)
    store.append("t", WorkflowStage.REPOSITORY_CONNECT, DONE)
    with pytest.raises(InvalidTransitionError):
        store.append("t", WorkflowStage.REPOSITORY_CONNECT, DONE)
    assert len(store.history("t")) == 2


def test_nothing_follows_a_terminal_stage(store: PostgresCheckpointStore) -> None:
    store.append("t", WorkflowStage.START, DONE)
    store.append("t", WorkflowStage.FAILED, ExecutionStatus.FAILED)
    with pytest.raises(InvalidTransitionError):
        store.append("t", WorkflowStage.REPOSITORY_CONNECT, DONE)


def test_invalid_thread_id_is_rejected(store: PostgresCheckpointStore) -> None:
    with pytest.raises(pydantic.ValidationError):
        store.append("../escape", WorkflowStage.START, DONE)
    assert store.history("../escape") == []


def test_concurrent_appends_never_duplicate_sequences(
    store: PostgresCheckpointStore,
) -> None:
    store.append("shared", WorkflowStage.START, DONE)
    store.append("shared", WorkflowStage.REPOSITORY_CONNECT, IP)

    def write(_: int) -> int:
        # Same stage, same IN_PROGRESS status: each write is a legal re-record.
        return store.append("shared", WorkflowStage.REPOSITORY_CONNECT, IP).sequence

    with ThreadPoolExecutor(max_workers=8) as pool:
        sequences = list(pool.map(write, range(40)))

    assert sorted(sequences) == list(range(3, 43))
    assert [checkpoint.sequence for checkpoint in store.history("shared")] == list(
        range(1, 43)
    )


def test_migrations_downgrade_and_upgrade_again() -> None:
    config = _alembic_config()
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    with psycopg.connect(DSN) as connection:
        found = connection.execute(
            "SELECT to_regclass('public.agent_checkpoints') IS NOT NULL"
        ).fetchone()
    assert found is not None and found[0] is True
