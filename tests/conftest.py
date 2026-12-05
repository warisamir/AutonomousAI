from __future__ import annotations

from pathlib import Path

import pytest

from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore

SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "agent.db"


@pytest.fixture
def store(db_path: Path) -> SQLiteCheckpointStore:
    return SQLiteCheckpointStore(db_path)
