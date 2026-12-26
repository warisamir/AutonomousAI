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


@pytest.fixture(autouse=True)
def _no_shared_llm_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must never read or write the real response cache, and they pin the
    classic strong-only routing unless a test opts in to cheap-first."""
    monkeypatch.setenv("REPO_AGENT_LLM_CACHE_ENABLED", "false")
    monkeypatch.setenv("REPO_AGENT_LLM_CAUSE_STRATEGY", "strong-only")
