"""GitHub App authentication: app JWT and short-lived installation tokens.

Flow:
1. Sign a short-lived JWT with the App's private key (RS256).
2. Exchange it at ``POST /app/installations/{id}/access_tokens`` for an
   installation token, requesting only the permissions the agent needs.
3. Cache the installation token until shortly before it expires.

Tokens and keys are wrapped in ``SecretStr`` so they do not appear in reprs or
logs. Error messages carry status codes only, never response bodies.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import httpx
import jwt
from pydantic import SecretStr

from repo_agent.config import require_https_url

# GitHub accepts app JWTs for at most 10 minutes; back-dating tolerates clock skew.
JWT_BACKDATE = timedelta(seconds=60)
JWT_LIFETIME = timedelta(minutes=9)
MAX_KEY_BYTES = 16 * 1024
API_VERSION = "2022-11-28"

# Least privilege for Phase 2 (read-only). Phase 6 requests write access
# separately, for the single operation that needs it.
DEFAULT_PERMISSIONS: Mapping[str, str] = {
    "metadata": "read",
    "contents": "read",
    "issues": "read",
}


class GitHubConfigError(RuntimeError):
    """GitHub App settings are missing or malformed."""


class GitHubAuthError(RuntimeError):
    """GitHub refused or failed an authentication request."""


@dataclass(frozen=True)
class AppCredentials:
    app_id: str
    private_key: SecretStr = field(repr=False)


@dataclass(frozen=True)
class InstallationToken:
    token: SecretStr = field(repr=False)
    expires_at: datetime

    def is_fresh(self, now: datetime, margin: timedelta) -> bool:
        return now + margin < self.expires_at


class TokenSource(Protocol):
    """Port for anything that can hand out a GitHub access token."""

    def get_token(self) -> SecretStr: ...


def _utcnow() -> datetime:
    return datetime.now(UTC)


def load_app_credentials(app_id: str | None, key_path: Path | None) -> AppCredentials:
    """Read the App ID and private key, failing with a clear message if unset."""
    if not app_id or key_path is None:
        raise GitHubConfigError(
            "GitHub App is not configured: set REPO_AGENT_GITHUB_APP_ID and "
            "REPO_AGENT_GITHUB_PRIVATE_KEY_PATH"
        )
    if not app_id.isdigit():
        raise GitHubConfigError("REPO_AGENT_GITHUB_APP_ID must be numeric")
    if not key_path.is_file():
        raise GitHubConfigError(f"private key file not found: {key_path.name}")
    if key_path.stat().st_size > MAX_KEY_BYTES:
        raise GitHubConfigError("private key file is unexpectedly large")
    return AppCredentials(
        app_id=app_id, private_key=SecretStr(key_path.read_text("utf-8"))
    )


def build_app_jwt(credentials: AppCredentials, now: datetime) -> str:
    """Create an RS256 JWT identifying the GitHub App at time ``now``."""
    issued_at = now - JWT_BACKDATE
    payload = {
        "iat": int(issued_at.timestamp()),
        "exp": int((issued_at + JWT_LIFETIME).timestamp()),
        "iss": credentials.app_id,
    }
    try:
        return jwt.encode(
            payload,
            credentials.private_key.get_secret_value(),
            algorithm="RS256",
        )
    except (ValueError, TypeError, jwt.PyJWTError):
        # The message is generic on purpose: the underlying error may echo key fragments.
        raise GitHubConfigError("private key is not a valid RSA PEM key") from None


class InstallationTokenProvider:
    """Fetches and caches an installation token for one App installation."""

    def __init__(
        self,
        credentials: AppCredentials,
        installation_id: int,
        *,
        base_url: str = "https://api.github.com",
        permissions: Mapping[str, str] = DEFAULT_PERMISSIONS,
        clock: Callable[[], datetime] = _utcnow,
        refresh_margin: timedelta = timedelta(minutes=5),
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if installation_id < 1:
            raise GitHubConfigError("installation id must be a positive integer")
        self._credentials = credentials
        self._installation_id = installation_id
        self._permissions = dict(permissions)
        self._clock = clock
        self._margin = refresh_margin
        self._lock = threading.Lock()
        self._cached_token: InstallationToken | None = None
        self._client = httpx.Client(
            base_url=require_https_url(base_url),
            timeout=timeout,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "repo-agent",
            },
        )

    def get_token(self) -> SecretStr:
        """Return a valid installation token, refreshing it near expiry."""
        with self._lock:
            now = self._clock()
            if self._cached_token is None or not self._cached_token.is_fresh(
                now, self._margin
            ):
                self._cached_token = self._fetch(now)
            return self._cached_token.token

    def close(self) -> None:
        self._client.close()

    def _fetch(self, now: datetime) -> InstallationToken:
        app_jwt = build_app_jwt(self._credentials, now)
        try:
            response = self._client.post(
                f"/app/installations/{self._installation_id}/access_tokens",
                json={"permissions": self._permissions},
                headers={"Authorization": f"Bearer {app_jwt}"},
            )
        except httpx.HTTPError as exc:
            raise GitHubAuthError(
                f"token request failed: {type(exc).__name__}"
            ) from None

        if response.status_code != 201:
            raise GitHubAuthError(
                f"installation token request returned HTTP {response.status_code}"
            )
        try:
            response_json = response.json()
            token = response_json["token"]
            expires_raw = response_json["expires_at"]
            if not isinstance(token, str):
                raise TypeError("token is not a string")
            expires_at = datetime.fromisoformat(str(expires_raw))
        except (ValueError, KeyError, TypeError):
            raise GitHubAuthError("unexpected installation token response") from None
        if expires_at.tzinfo is None:
            raise GitHubAuthError("installation token expiry has no timezone")
        return InstallationToken(token=SecretStr(token), expires_at=expires_at)
