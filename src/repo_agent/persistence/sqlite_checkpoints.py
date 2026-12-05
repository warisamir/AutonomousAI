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
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def append(
        self,
        thread_id: str,
        stage: WorkflowStage,
        status: ExecutionStatus,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
    ) -> Checkpoint:
        body = payload if payload is not None else {}
        now = datetime.now(UTC)
        # Validate every field through the domain model before touching disk.
        # The sequence is a placeholder here; the real one is allocated below.
        Checkpoint(
            thread_id=thread_id,
            sequence=1,
            stage=stage,
            status=status,
            commit_sha=commit_sha,
            payload=body,
            created_at=now,
        )
        encoded = json.dumps(body, sort_keys=True)

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_seq "
                    "FROM agent_checkpoints WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                sequence = int(row["next_seq"])
                conn.execute(
                    "INSERT INTO agent_checkpoints "
                    "(thread_id, sequence, stage, status, commit_sha, payload, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        sequence,
                        stage.value,
                        status.value,
                        commit_sha,
                        encoded,
                        now.isoformat(),
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        return Checkpoint(
            thread_id=thread_id,
            sequence=sequence,
            stage=stage,
            status=status,
            commit_sha=commit_sha,
            payload=body,
            created_at=now,
        )

    def latest(self, thread_id: str) -> Checkpoint | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return _to_checkpoint(row) if row is not None else None

    def history(self, thread_id: str) -> list[Checkpoint]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = ? ORDER BY sequence ASC",
                (thread_id,),
            ).fetchall()
        return [_to_checkpoint(row) for row in rows]


def _to_checkpoint(row: sqlite3.Row) -> Checkpoint:
    return Checkpoint(
        thread_id=row["thread_id"],
        sequence=row["sequence"],
        stage=WorkflowStage(row["stage"]),
        status=ExecutionStatus(row["status"]),
        commit_sha=row["commit_sha"],
        payload=json.loads(row["payload"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )
