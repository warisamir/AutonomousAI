"""FastAPI application factory.

Phase 1 exposes health, the investigation timeline, and resume planning. Phase 2
adds the GitHub webhook receiver (signature-checked, deduplicated, record-only).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Query, Request, Response

from repo_agent import __version__
from repo_agent.config import Settings
from repo_agent.domain.identifiers import COMMIT_SHA_PATTERN, THREAD_ID_PATTERN
from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore
from repo_agent.github.webhook import (
    MAX_WEBHOOK_BYTES,
    is_valid_delivery_id,
    is_valid_event_name,
    verify_signature,
)
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.persistence.webhook_deliveries import DeliveryLog
from repo_agent.workflow.resume import ResumePlan, plan_resume

ThreadId = Annotated[str, Path(pattern=THREAD_ID_PATTERN)]
CommitSha = Annotated[str | None, Query(pattern=COMMIT_SHA_PATTERN)]


async def _read_limited_body(request: Request) -> bytes:
    """Read the request body, refusing anything over ``MAX_WEBHOOK_BYTES``.

    The declared Content-Length is checked first so a large upload is refused
    without being read. The streamed total is still checked, because a client
    can lie about or omit the header.
    """
    declared_length = request.headers.get("content-length")
    if (
        declared_length is not None
        and declared_length.isdigit()
        and int(declared_length) > MAX_WEBHOOK_BYTES
    ):
        raise HTTPException(status_code=413, detail="payload too large")
    chunks: list[bytes] = []
    bytes_received = 0
    async for chunk in request.stream():
        bytes_received += len(chunk)
        if bytes_received > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="payload too large")
        chunks.append(chunk)
    return b"".join(chunks)


def create_app(
    settings: Settings | None = None,
    store: CheckpointStore | None = None,
    deliveries: DeliveryLog | None = None,
) -> FastAPI:
    settings = settings or Settings()
    store = store or SQLiteCheckpointStore(settings.database_path)
    deliveries = deliveries or DeliveryLog(settings.database_path)

    app = FastAPI(title="Repo Agent", version=__version__)
    app.state.store = store
    app.state.deliveries = deliveries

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
    def resume_plan(
        thread_id: ThreadId, current_commit_sha: CommitSha = None
    ) -> ResumePlan:
        return plan_resume(store, thread_id, current_commit_sha)

    @app.post("/api/v1/webhooks/github", tags=["webhooks"], status_code=202)
    async def github_webhook(request: Request, response: Response) -> dict[str, str]:
        """Accept a signed GitHub delivery and record it once.

        Nothing in the payload is acted on yet; event handling comes later. The
        response never echoes the body, the signature, or the secret.
        """
        secret = settings.github_webhook_secret
        if secret is None or not secret.get_secret_value():
            raise HTTPException(
                status_code=503, detail="webhook receiver not configured"
            )

        body = await _read_limited_body(request)

        if not verify_signature(
            secret, body, request.headers.get("x-hub-signature-256")
        ):
            raise HTTPException(status_code=401, detail="invalid signature")

        delivery_id = request.headers.get("x-github-delivery", "")
        event = request.headers.get("x-github-event", "")
        if not is_valid_delivery_id(delivery_id) or not is_valid_event_name(event):
            raise HTTPException(
                status_code=400, detail="missing or malformed delivery headers"
            )

        if deliveries.record(delivery_id, event):
            return {"status": "accepted"}
        response.status_code = 200  # redelivery of an event already recorded
        return {"status": "duplicate"}

    return app
