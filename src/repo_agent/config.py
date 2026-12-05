"""Typed application settings loaded from environment variables.

All variables use the ``REPO_AGENT_`` prefix. Secrets must never have default
values here: a missing secret must fail at startup, not at first use.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from repo_agent.domain.identifiers import require_https_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REPO_AGENT_",
        env_file=".env",
        extra="ignore",
    )

    database_path: Path = Path("data/agent.db")
    # PostgreSQL DSN, e.g. postgresql://user:password@host:5432/db. It holds a
    # password, so it is a SecretStr and has no default. Used by Alembic and the
    # PostgreSQL checkpoint adapter; the API still uses database_path (see LLD).
    database_url: SecretStr | None = None
    artifact_root: Path = Path("data/artifacts")
    # Bound to loopback by default: the API has no authentication yet.
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    log_level: str = "INFO"

    # GitHub App. The private key is read from a file path rather than an
    # environment value, so the key material itself never sits in env dumps.
    github_app_id: str | None = None
    github_private_key_path: Path | None = None
    github_installation_id: int | None = None
    github_api_base_url: str = "https://api.github.com"
    # Without this secret the webhook endpoint refuses every delivery (fail closed).
    github_webhook_secret: SecretStr | None = None

    @field_validator("github_api_base_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        return require_https_url(value)
