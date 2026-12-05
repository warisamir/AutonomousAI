"""Shared SQLite plumbing for every adapter that writes to the agent database.

Connections are short-lived: one per operation, opened and closed by the caller.
That keeps adapters safe to share across threads without a connection pool.

WAL mode is a persistent property of the database file, so it is set once when
the schema is created. Setting it on every connection (as earlier code did) adds
a round trip and a lock acquisition to every single read and write.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

BUSY_TIMEOUT_SECONDS = 30


def connect(path: Path) -> sqlite3.Connection:
    """Open a connection in autocommit mode; callers manage transactions explicitly."""
    connection = sqlite3.connect(
        path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    return connection


def initialise(path: Path, schema: str) -> None:
    """Create the parent directory, switch the file to WAL, and apply ``schema``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(schema)
