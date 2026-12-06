"""FastAPI application factory.

Phase 1 exposes health, the investigation timeline, and resume planning. Phase 2
adds the GitHub webhook receiver (signature-checked, deduplicated, record-only).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from repo_agent import __version__
from repo_agent.api.safeguards import install_safeguards
from repo_agent.config import Settings
from repo_agent.domain.identifiers import COMMIT_SHA_PATTERN, THREAD_ID_PATTERN
from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore, DeliveryRecorder, WorkQueue
from repo_agent.github.webhook import (
    MAX_WEBHOOK_BYTES,
    is_valid_delivery_id,
    is_valid_event_name,
    verify_signature,
)
from repo_agent.ingestion.events import parse_repository_list, work_from_event
from repo_agent.persistence.postgres_checkpoints import PostgresCheckpointStore
from repo_agent.persistence.postgres_deliveries import PostgresDeliveryLog
from repo_agent.persistence.postgres_work_queue import PostgresWorkQueue
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.persistence.sqlite_work_queue import SQLiteWorkQueue
from repo_agent.persistence.webhook_deliveries import DeliveryLog
from repo_agent.rca.report import InvestigationReport, build_report
from repo_agent.security.secrets import install_log_redaction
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
    deliveries: DeliveryRecorder | None = None,
    queue: WorkQueue | None = None,
) -> FastAPI:
    install_log_redaction()
    settings = settings or Settings()
    # One backend for both stores: PostgreSQL when REPO_AGENT_DATABASE_URL is
    # set, otherwise the SQLite file. Mixing them would split one investigation's
    # state across two databases.
    if settings.database_url is not None:
        dsn = settings.database_url.get_secret_value()
        store = store or PostgresCheckpointStore(dsn)
        deliveries = deliveries or PostgresDeliveryLog(dsn)
        queue = queue or PostgresWorkQueue(dsn)
    else:
        store = store or SQLiteCheckpointStore(settings.database_path)
        deliveries = deliveries or DeliveryLog(settings.database_path)
        queue = queue or SQLiteWorkQueue(settings.database_path)
    allowed = parse_repository_list(settings.ingest_repositories)

    if settings.api_require_token and settings.api_token is None:
        raise RuntimeError("api_require_token is set but api_token is not configured")
    if settings.api_token is None:
        logging.getLogger(__name__).warning(
            "API token not configured: /api/v1 is open. Keep the API on loopback."
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield  # graceful shutdown: uvicorn drains requests, then these run
        for resource in (store, deliveries):
            close = getattr(resource, "close", None)
            if callable(close):
                close()

    app = FastAPI(title="Repo Agent", version=__version__, lifespan=lifespan)
    install_safeguards(app, settings.api_token)
    app.state.store = store
    app.state.deliveries = deliveries
    app.state.queue = queue

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/ready", tags=["system"])
    def ready() -> JSONResponse:
        """Dependency check: the checkpoint store must answer."""
        try:
            store.latest("readiness-probe")
        except Exception:  # noqa: BLE001  any backend failure means "not ready"
            return JSONResponse({"status": "unavailable", "store": "down"}, 503)
        return JSONResponse({"status": "ready", "store": "up"})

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

    @app.get(
        "/api/v1/analyses/{thread_id}/report",
        tags=["analyses"],
        response_model=InvestigationReport,
    )
    def report(thread_id: ThreadId) -> InvestigationReport:
        """Read-only RCA report from stored checkpoints. It never starts analysis
        or calls an LLM: the API has no authentication, so nothing here can spend money."""
        built = build_report(store.history(thread_id))
        if built is None:
            raise HTTPException(status_code=404, detail="no checkpoints for thread")
        return built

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
            # Queue only; the API never starts an investigation (it can spend money).
            item = work_from_event(event, body, allowed, settings.ingest_label)
            if item is not None:
                queue.enqueue(item)
            return {"status": "accepted"}
        response.status_code = 200  # redelivery of an event already recorded
        return {"status": "duplicate"}

    return app
