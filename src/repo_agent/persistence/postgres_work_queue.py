"""PostgreSQL work queue with the same contract as the SQLite one.

``FOR UPDATE SKIP LOCKED`` lets several workers claim different items without
blocking each other. Schema is owned by Alembic (migration 0003).
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime

import psycopg
from psycopg.rows import dict_row

from repo_agent.domain.work import WorkItem, WorkStatus

_CLAIM = """
UPDATE work_items SET status = %s, updated_at = %s
WHERE thread_id = (
    SELECT thread_id FROM work_items WHERE status = %s
    ORDER BY created_at, thread_id LIMIT 1 FOR UPDATE SKIP LOCKED
)
RETURNING thread_id, repository, issue_number
"""


class PostgresWorkQueue:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _connect(self) -> psycopg.Connection[dict[str, object]]:
        return psycopg.connect(self._dsn, row_factory=dict_row)

    def enqueue(self, item: WorkItem) -> bool:
        now = datetime.now(UTC)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "INSERT INTO work_items (thread_id, repository, issue_number, status, "
                "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (thread_id) DO NOTHING",
                (
                    item.thread_id,
                    item.repository,
                    item.issue_number,
                    WorkStatus.PENDING.value,
                    now,
                    now,
                ),
            )
            connection.commit()
            return cursor.rowcount == 1

    def claim_next(self) -> WorkItem | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                _CLAIM,
                (WorkStatus.RUNNING.value, datetime.now(UTC), WorkStatus.PENDING.value),
            ).fetchone()
            connection.commit()
        if row is None:
            return None
        return WorkItem(
            thread_id=str(row["thread_id"]),
            repository=str(row["repository"]),
            issue_number=int(str(row["issue_number"])),
        )

    def finish(self, thread_id: str, error_type: str | None = None) -> None:
        status = WorkStatus.FAILED if error_type else WorkStatus.DONE
        with closing(self._connect()) as connection:
            connection.execute(
                "UPDATE work_items SET status = %s, error_type = %s, updated_at = %s "
                "WHERE thread_id = %s AND status = %s",
                (
                    status.value,
                    error_type,
                    datetime.now(UTC),
                    thread_id,
                    WorkStatus.RUNNING.value,
                ),
            )
            connection.commit()

    def pending_count(self) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM work_items WHERE status = %s",
                (WorkStatus.PENDING.value,),
            ).fetchone()
            return int(str(row["n"])) if row else 0
