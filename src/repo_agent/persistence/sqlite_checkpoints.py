"""SQLite adapter for the CheckpointStore port.

Each call opens its own connection, so the store is safe to share across
threads and survives process restarts (state lives in the database file).

Sequence numbers are allocated inside ``BEGIN IMMEDIATE`` so two writers on
the same thread cannot obtain the same sequence number.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_checkpoints (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id   TEXT    NOT NULL,
    sequence    INTEGER NOT NULL,
    stage       TEXT    NOT NULL,
    status      TEXT    NOT NULL,
    commit_sha  TEXT,
    payload     TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    UNIQUE (thread_id, sequence)
);
"""


class SQLiteCheckpointStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(_SCHEMA)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def append(
        self,
        thread_id: str,
        stage: WorkflowStage,
        status: ExecutionStatus,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
    ) -> Checkpoint:
        payload_data = payload if payload is not None else {}
        now = datetime.now(UTC)
        # Validate every field through the domain model before touching disk.
        # The sequence is a placeholder here; the real one is allocated below.
        Checkpoint(
            thread_id=thread_id,
            sequence=1,
            stage=stage,
            status=status,
            commit_sha=commit_sha,
            payload=payload_data,
            created_at=now,
        )
        payload_json = json.dumps(payload_data, sort_keys=True)

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                checkpoint_row = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_seq "
                    "FROM agent_checkpoints WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                sequence = int(checkpoint_row["next_seq"])
                connection.execute(
                    "INSERT INTO agent_checkpoints "
                    "(thread_id, sequence, stage, status, commit_sha, payload, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        sequence,
                        stage.value,
                        status.value,
                        commit_sha,
                        payload_json,
                        now.isoformat(),
                    ),
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise

        return Checkpoint(
            thread_id=thread_id,
            sequence=sequence,
            stage=stage,
            status=status,
            commit_sha=commit_sha,
            payload=payload_data,
            created_at=now,
        )

    def latest(self, thread_id: str) -> Checkpoint | None:
        with closing(self._connect()) as connection:
            checkpoint_row = connection.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return _to_checkpoint(checkpoint_row) if checkpoint_row is not None else None

    def history(self, thread_id: str) -> list[Checkpoint]:
        with closing(self._connect()) as connection:
            checkpoint_rows = connection.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = ? ORDER BY sequence ASC",
                (thread_id,),
            ).fetchall()
        return [_to_checkpoint(checkpoint_row) for checkpoint_row in checkpoint_rows]


def _to_checkpoint(checkpoint_row: sqlite3.Row) -> Checkpoint:
    return Checkpoint(
        thread_id=checkpoint_row["thread_id"],
        sequence=checkpoint_row["sequence"],
        stage=WorkflowStage(checkpoint_row["stage"]),
        status=ExecutionStatus(checkpoint_row["status"]),
        commit_sha=checkpoint_row["commit_sha"],
        payload=json.loads(checkpoint_row["payload"]),
        created_at=datetime.fromisoformat(checkpoint_row["created_at"]),
    )
