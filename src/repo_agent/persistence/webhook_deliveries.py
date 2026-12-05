"""SQLite log of accepted webhook deliveries, used to drop redelivered events.

GitHub redelivers on timeouts and on manual redelivery, always with the same
``X-GitHub-Delivery`` ID. ``record`` inserts that ID once; the primary key
makes the insert atomic, so concurrent duplicates cannot both win. The log is
in the same database file as checkpoints, so it survives restarts.

Only the delivery ID, event name, and receipt time are stored. Payload bodies
are never persisted here.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from repo_agent.persistence.sqlite import connect, initialise

_SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id  TEXT PRIMARY KEY,
    event        TEXT NOT NULL,
    received_at  TEXT NOT NULL
);
"""

_INSERT_IF_NEW = (
    "INSERT OR IGNORE INTO webhook_deliveries (delivery_id, event, received_at) "
    "VALUES (?, ?, ?)"
)


class DeliveryLog:
    def __init__(self, path: Path) -> None:
        self._path = path
        initialise(path, _SCHEMA)

    @property
    def path(self) -> Path:
        return self._path

    def record(self, delivery_id: str, event: str) -> bool:
        """Store the delivery. Returns True if new, False if it was already seen."""
        with closing(connect(self._path)) as connection:
            cursor = connection.execute(
                _INSERT_IF_NEW, (delivery_id, event, datetime.now(UTC).isoformat())
            )
            return cursor.rowcount == 1
