"""PostgreSQL log of accepted webhook deliveries.

Same contract as the SQLite ``DeliveryLog``: only the delivery ID, event name
and receipt time are stored, never the payload. ``ON CONFLICT DO NOTHING`` on
the primary key makes the insert atomic, so concurrent duplicates cannot both
win. Schema is owned by Alembic (migration 0002).
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime

import psycopg

_INSERT_IF_NEW = (
    "INSERT INTO webhook_deliveries (delivery_id, event, received_at) "
    "VALUES (%s, %s, %s) ON CONFLICT (delivery_id) DO NOTHING"
)


class PostgresDeliveryLog:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def record(self, delivery_id: str, event: str) -> bool:
        """Store the delivery. Returns True if new, False if it was already seen."""
        with closing(psycopg.connect(self._dsn)) as connection:
            cursor = connection.execute(
                _INSERT_IF_NEW, (delivery_id, event, datetime.now(UTC))
            )
            connection.commit()
            return cursor.rowcount == 1
