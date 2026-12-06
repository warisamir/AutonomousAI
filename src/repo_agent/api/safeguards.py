"""Operational safeguards for the HTTP API: auth, request IDs, structured logs.

- Bearer-token auth guards every /api/v1 route except the webhook (which has its
  own HMAC signature). /health and /ready stay open for probes.
- Every response carries an ``X-Request-ID``. A client-supplied value is kept
  only if it is short and plain, so it cannot inject log lines.
- Access logs are one JSON object per request, passed through secret redaction.
  Tokens, query strings and bodies are never logged.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
import uuid

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from starlette.middleware.base import RequestResponseEndpoint

from repo_agent.security.secrets import redact

logger = logging.getLogger("repo_agent.access")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_OPEN_PATHS = frozenset({"/health", "/ready", "/docs", "/openapi.json"})
_OPEN_PREFIXES = ("/api/v1/webhooks/",)


def token_matches(expected: SecretStr, header: str | None) -> bool:
    """Constant-time check of an ``Authorization: Bearer <token>`` header."""
    if header is None or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(
        header[len("Bearer ") :].encode(), expected.get_secret_value().encode()
    )


def install_safeguards(app: FastAPI, api_token: SecretStr | None) -> None:
    @app.middleware("http")
    async def guard(request: Request, call_next: RequestResponseEndpoint) -> Response:
        supplied = request.headers.get("x-request-id", "")
        request_id = supplied if _REQUEST_ID.match(supplied) else uuid.uuid4().hex
        started = time.perf_counter()
        path = request.url.path
        protected = path not in _OPEN_PATHS and not path.startswith(_OPEN_PREFIXES)
        if (
            api_token is not None
            and protected
            and not token_matches(api_token, request.headers.get("authorization"))
        ):
            response: Response = JSONResponse(
                {"detail": "authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        else:
            response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            redact(
                json.dumps(
                    {
                        "request_id": request_id,
                        "method": request.method,
                        "path": path,
                        "status": response.status_code,
                        "ms": round((time.perf_counter() - started) * 1000, 1),
                    }
                )
            )
        )
        return response
