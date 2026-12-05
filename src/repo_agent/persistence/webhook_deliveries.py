"""SQLite log of accepted webhook deliveries, used to drop redelivered events.

GitHub redelivers on timeouts and on manual redelivery, always with the same
``X-GitHub-Delivery`` ID. ``record`` inserts that ID once; the primary key
makes the insert atomic, so concurrent duplicates cannot both win. The log is
in the same database file as checkpoints, so it survives restarts.

Only the delivery ID, event name, and receipt time are stored. Payload bodies
are never persisted here.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id  TEXT PRIMARY KEY,
    event        TEXT NOT NULL,
    received_at  TEXT NOT NULL
);
"""


class DeliveryLog:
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
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def record(self, delivery_id: str, event: str) -> bool:
        """Store the delivery. Returns True if new, False if it was already seen."""
        with closing(self._connect()) as connection:
            insert_cursor = connection.execute(
                "INSERT OR IGNORE INTO webhook_deliveries "
                "(delivery_id, event, received_at) VALUES (?, ?, ?)",
                (delivery_id, event, datetime.now(UTC).isoformat()),
            )
            return insert_cursor.rowcount == 1
