"""HTTP client factory shared by every GitHub REST adapter.

Centralising the client means the required API version, media type and
User-Agent are set in exactly one place, and HTTPS is checked on the base URL
before any request can be sent.
"""

from __future__ import annotations

import httpx

from repo_agent.domain.identifiers import require_https_url

API_VERSION = "2022-11-28"
DEFAULT_API_BASE_URL = "https://api.github.com"
DEFAULT_TIMEOUT_SECONDS = 10.0


def build_api_client(
    base_url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Return a client bound to ``base_url``. Raises ``ValueError`` for non-HTTPS URLs."""
    return httpx.Client(
        base_url=require_https_url(base_url),
        timeout=timeout,
        transport=transport,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "repo-agent",
        },
    )
