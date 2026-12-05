"""SQLite adapter for the CheckpointStore port.

Sequence numbers are allocated inside ``BEGIN IMMEDIATE``, so concurrent writers
for the same thread cannot obtain the same number. The domain model is built
inside that transaction, so a rejected checkpoint rolls back and leaves no row.
"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage, validate_append
from repo_agent.persistence.sqlite import connect, initialise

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

# UNIQUE(thread_id, sequence) already provides the index that the reads below use.
_LATEST_ROW = (
    "SELECT sequence, stage, status FROM agent_checkpoints "
    "WHERE thread_id = ? ORDER BY sequence DESC LIMIT 1"
)
_INSERT = (
    "INSERT INTO agent_checkpoints "
    "(thread_id, sequence, stage, status, commit_sha, payload, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)


class SQLiteCheckpointStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        initialise(path, _SCHEMA)

    @property
    def path(self) -> Path:
        return self._path

    def append(
        self,
        thread_id: str,
        stage: WorkflowStage,
        status: ExecutionStatus,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
    ) -> Checkpoint:
        now = datetime.now(UTC)
        with closing(connect(self._path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                # The transition check reads the latest row inside the same write
                # transaction, so no other writer can change it in between. A
                # failure rolls back and writes nothing.
                latest = connection.execute(_LATEST_ROW, (thread_id,)).fetchone()
                previous = (
                    (
                        WorkflowStage(latest["stage"]),
                        ExecutionStatus(latest["status"]),
                    )
                    if latest is not None
                    else None
                )
                validate_append(previous, stage)
                next_sequence = (latest["sequence"] + 1) if latest is not None else 1
                checkpoint = Checkpoint(
                    thread_id=thread_id,
                    sequence=next_sequence,
                    stage=stage,
                    status=status,
                    commit_sha=commit_sha,
                    payload=payload if payload is not None else {},
                    created_at=now,
                )
                connection.execute(
                    _INSERT,
                    (
                        checkpoint.thread_id,
                        checkpoint.sequence,
                        checkpoint.stage.value,
                        checkpoint.status.value,
                        checkpoint.commit_sha,
                        json.dumps(checkpoint.payload, sort_keys=True),
                        now.isoformat(),
                    ),
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return checkpoint

    def latest(self, thread_id: str) -> Checkpoint | None:
        with closing(connect(self._path)) as connection:
            row = connection.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return _to_checkpoint(row) if row is not None else None

    def history(self, thread_id: str) -> list[Checkpoint]:
        with closing(connect(self._path)) as connection:
            rows = connection.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = ? ORDER BY sequence ASC",
                (thread_id,),
            ).fetchall()
        return [_to_checkpoint(row) for row in rows]


def _to_checkpoint(row: Any) -> Checkpoint:
    return Checkpoint(
        thread_id=row["thread_id"],
        sequence=row["sequence"],
        stage=WorkflowStage(row["stage"]),
        status=ExecutionStatus(row["status"]),
        commit_sha=row["commit_sha"],
        payload=json.loads(row["payload"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )
