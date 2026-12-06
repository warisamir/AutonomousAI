"""SQLite work queue. The thread id is the primary key, which makes enqueueing
idempotent; claiming runs inside ``BEGIN IMMEDIATE`` so two workers never take
the same item. Only identifiers and a failure type are stored, never issue text.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from repo_agent.domain.work import WorkItem, WorkStatus
from repo_agent.persistence.sqlite import connect, initialise

_SCHEMA = """
CREATE TABLE IF NOT EXISTS work_items (
    thread_id    TEXT PRIMARY KEY,
    repository   TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    status       TEXT NOT NULL,
    error_type   TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS work_items_status_created ON work_items (status, created_at);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SQLiteWorkQueue:
    def __init__(self, path: Path) -> None:
        self._path = path
        initialise(path, _SCHEMA)

    def enqueue(self, item: WorkItem) -> bool:
        with closing(connect(self._path)) as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO work_items VALUES (?, ?, ?, ?, NULL, ?, ?)",
                (
                    item.thread_id,
                    item.repository,
                    item.issue_number,
                    WorkStatus.PENDING.value,
                    _now(),
                    _now(),
                ),
            )
            return cursor.rowcount == 1

    def claim_next(self) -> WorkItem | None:
        with closing(connect(self._path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM work_items WHERE status = ? ORDER BY created_at, thread_id LIMIT 1",
                (WorkStatus.PENDING.value,),
            ).fetchone()
            if row is None:
                connection.execute("COMMIT")
                return None
            connection.execute(
                "UPDATE work_items SET status = ?, updated_at = ? WHERE thread_id = ?",
                (WorkStatus.RUNNING.value, _now(), row["thread_id"]),
            )
            connection.execute("COMMIT")
            return WorkItem(
                thread_id=row["thread_id"],
                repository=row["repository"],
                issue_number=row["issue_number"],
            )

    def finish(self, thread_id: str, error_type: str | None = None) -> None:
        status = WorkStatus.FAILED if error_type else WorkStatus.DONE
        with closing(connect(self._path)) as connection:
            connection.execute(
                "UPDATE work_items SET status = ?, error_type = ?, updated_at = ? "
                "WHERE thread_id = ? AND status = ?",
                (status.value, error_type, _now(), thread_id, WorkStatus.RUNNING.value),
            )

    def pending_count(self) -> int:
        with closing(connect(self._path)) as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM work_items WHERE status = ?",
                (WorkStatus.PENDING.value,),
            ).fetchone()
            return int(row["n"])
