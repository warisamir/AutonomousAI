"""PostgreSQL adapter for the CheckpointStore port.

Each append runs in one transaction that first takes a transaction-scoped
advisory lock on the thread. Writers for the same thread queue on that lock, so
the transition check and the sequence allocation see the latest checkpoint
exactly as they would in the SQLite adapter. Writers for different threads do
not block each other. ``UNIQUE (thread_id, sequence)`` is kept as a backstop.

Schema is owned by Alembic migrations (``migrations/``), not by this module.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage, validate_append

_LOCK_THREAD = "SELECT pg_advisory_xact_lock(hashtext(%s))"
_LATEST_ROW = (
    "SELECT sequence, stage, status FROM agent_checkpoints "
    "WHERE thread_id = %s ORDER BY sequence DESC LIMIT 1"
)
_INSERT = (
    "INSERT INTO agent_checkpoints "
    "(thread_id, sequence, stage, status, commit_sha, payload, created_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)


class PostgresCheckpointStore:
    def __init__(self, dsn: str) -> None:
        # Connections are opened per operation, mirroring the SQLite adapter, so
        # the store is safe to share across threads without a pool.
        self._dsn = dsn

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self._dsn, row_factory=dict_row)

    def append(
        self,
        thread_id: str,
        stage: WorkflowStage,
        status: ExecutionStatus,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
    ) -> Checkpoint:
        now = datetime.now(UTC)
        with closing(self._connect()) as connection, connection.transaction():
            connection.execute(_LOCK_THREAD, (thread_id,))
            latest = connection.execute(_LATEST_ROW, (thread_id,)).fetchone()
            previous = (
                (WorkflowStage(latest["stage"]), ExecutionStatus(latest["status"]))
                if latest is not None
                else None
            )
            validate_append(previous, stage)
            next_sequence = (latest["sequence"] + 1) if latest is not None else 1
            # Building the model validates thread id, commit SHA and payload. A
            # failure raises here, the transaction rolls back, and nothing is written.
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
                    Jsonb(checkpoint.payload),
                    now,
                ),
            )
        return checkpoint

    def latest(self, thread_id: str) -> Checkpoint | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = %s "
                "ORDER BY sequence DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return _to_checkpoint(row) if row is not None else None

    def history(self, thread_id: str) -> list[Checkpoint]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM agent_checkpoints WHERE thread_id = %s "
                "ORDER BY sequence ASC",
                (thread_id,),
            ).fetchall()
        return [_to_checkpoint(row) for row in rows]


def _to_checkpoint(row: dict[str, Any]) -> Checkpoint:
    return Checkpoint(
        thread_id=row["thread_id"],
        sequence=row["sequence"],
        stage=WorkflowStage(row["stage"]),
        status=ExecutionStatus(row["status"]),
        commit_sha=row["commit_sha"],
        payload=row["payload"],
        created_at=row["created_at"],
    )
