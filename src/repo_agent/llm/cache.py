"""Local response cache: an identical request is never paid for twice.

The key is a SHA-256 of everything that determines the answer (model, system
prompt, user prompt, output cap), so changed code, a different model or a new
prompt is a different key and can never return a stale reply. Reruns,
resumes and repeated findings cost nothing.

Only successful, non-empty replies are stored, after secret redaction. The file
holds text derived from the repository, so it lives under ``data/`` (git-ignored)
and stays on this machine. Delete it any time; nothing depends on it.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from repo_agent.security.secrets import redact

_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_cache (
    key        TEXT PRIMARY KEY,
    model      TEXT NOT NULL,
    reply      TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""
MAX_REPLY_CHARS = 20_000


def cache_key(model: str, system: str, user: str, max_tokens: int) -> str:
    material = json.dumps([model, system, user, max_tokens], ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class ResponseCache:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def get(self, key: str) -> str | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT reply FROM llm_cache WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else str(row["reply"])

    def put(self, key: str, model: str, reply: str) -> None:
        if not reply.strip():
            return
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO llm_cache VALUES (?, ?, ?, ?)",
                (
                    key,
                    model,
                    redact(reply)[:MAX_REPLY_CHARS],
                    datetime.now(UTC).isoformat(),
                ),
            )
