"""FastAPI application factory.

Phase 1 exposes health, the investigation timeline, and resume planning. Other
endpoints from the specification are added with their milestones.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Query

from repo_agent import __version__
from repo_agent.config import Settings
from repo_agent.domain.models import THREAD_ID_PATTERN, Checkpoint
from repo_agent.domain.ports import CheckpointStore
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.workflow.resume import ResumePlan, plan_resume

ThreadId = Annotated[str, Path(pattern=THREAD_ID_PATTERN)]
CommitSha = Annotated[str | None, Query(pattern=r"^[0-9a-f]{40}$")]


def create_app(
    settings: Settings | None = None,
    store: CheckpointStore | None = None,
) -> FastAPI:
    settings = settings or Settings()
    store = store or SQLiteCheckpointStore(settings.database_path)

    app = FastAPI(title="Repo Agent", version=__version__)
    app.state.store = store

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get(
        "/api/v1/analyses/{thread_id}/timeline",
        tags=["analyses"],
        response_model=list[Checkpoint],
    )
    def timeline(thread_id: ThreadId) -> list[Checkpoint]:
        history = store.history(thread_id)
        if not history:
            raise HTTPException(status_code=404, detail="no checkpoints for thread")
        return history

    @app.get(
        "/api/v1/analyses/{thread_id}/resume-plan",
        tags=["analyses"],
        response_model=ResumePlan,
    )
    def resume_plan(thread_id: ThreadId, current_commit_sha: CommitSha = None) -> ResumePlan:
        return plan_resume(store, thread_id, current_commit_sha)

    return app
