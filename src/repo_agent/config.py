"""Typed application settings loaded from environment variables.

All variables use the ``REPO_AGENT_`` prefix. Secrets must never have default
values here: a missing secret must fail at startup, not at first use.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from repo_agent.domain.identifiers import require_https_url
from repo_agent.llm.budget import MAX_BUDGET_USD, PRICES


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REPO_AGENT_",
        env_file=".env",
        extra="ignore",
        # Validation errors must never quote the offending value: for a secret
        # field that would print the secret into logs and tracebacks.
        hide_input_in_errors=True,
    )

    database_path: Path = Path("data/agent.db")
    # PostgreSQL DSN, e.g. postgresql://user:password@host:5432/db. It holds a
    # password, so it is a SecretStr and has no default. When set, the API, the
    # CLIs and Alembic all use PostgreSQL; otherwise they use database_path (SQLite).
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

    # Anthropic API key for the reasoning adapter. SecretStr masks it in repr,
    # str and model dumps. It exists only here: it is never written to
    # checkpoints, never returned by the API, and never passed to subprocesses
    # (their environment is an allow-list, see process.py).
    anthropic_api_key: SecretStr | None = None

    # Issue ingestion. Nothing is queued unless the repository is listed here
    # (comma-separated owner/name) and an issue gets the trigger label.
    ingest_repositories: str = ""
    ingest_label: str = "agent-investigate"

    # Bearer token for /api/v1. Set it before exposing the API beyond loopback.
    # With api_require_token=true the app refuses to start without one.
    api_token: SecretStr | None = None
    api_require_token: bool = False

    # Model and spend limits. The budget can never exceed MAX_BUDGET_USD ($5)
    # whatever the environment says; the default leaves headroom for estimate error.
    # Root cause and fix proposals use the stronger model; edge cases and the
    # independent review use a cheaper, different one (about 20x less per token).
    anthropic_model: str = "claude-sonnet-5-5"
    anthropic_review_model: str = "claude-haiku-5-5"
    llm_budget_usd: Decimal = Field(default=Decimal("4.00"), gt=0, le=MAX_BUDGET_USD)
    llm_ledger_path: Path = Path("data/llm_budget.db")
    # Local image used to run untrusted repository tests (docker/sandbox.Dockerfile).
    sandbox_image: str = "repo-agent-sandbox:1"
    # Where fix attempts are made: throwaway copies, never the original project.
    repair_workspace_dir: Path = Path("data/workspaces")
    # Identity on fix commits. Override with your own in .env if you prefer.
    git_author_name: str = "repo-agent"
    git_author_email: str = "repo-agent@example.invalid"
    llm_max_output_tokens: int = Field(default=1500, ge=256, le=4000)
    llm_max_calls_per_run: int = Field(default=60, ge=1, le=500)
    # "cheap-first": the cheap model tries each root cause and the strong model
    # is paid for only when that fails. "strong-only": always the strong model.
    llm_cause_strategy: Literal["cheap-first", "strong-only"] = "cheap-first"
    # Identical requests are answered from a local cache at no cost.
    llm_cache_enabled: bool = True
    llm_cache_path: Path = Path("data/llm_cache.db")
    # Semantic code search and read-only code tools for root-cause analysis. Off
    # by default: it needs the "search" extra, and each tool round is one more
    # paid request (still under the call cap and the budget).
    llm_code_search: bool = False
    llm_max_tool_rounds: int = Field(default=3, ge=1, le=8)

    @field_validator("anthropic_model", "anthropic_review_model")
    @classmethod
    def _known_model(cls, value: str) -> str:
        if value not in PRICES:
            raise ValueError(f"anthropic_model must be one of {sorted(PRICES)}")
        return value

    @field_validator("anthropic_api_key")
    @classmethod
    def _anthropic_key_shape(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None  # an empty value in .env means "not configured"
        raw = value.get_secret_value()
        if not raw.startswith("sk-ant-") or any(char.isspace() for char in raw):
            raise ValueError("anthropic_api_key is not a valid Anthropic key")
        return value

    @field_validator("api_token")
    @classmethod
    def _api_token_strength(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        if len(value.get_secret_value()) < 24:
            raise ValueError("api_token must be at least 24 characters")
        return value

    @field_validator("database_url")
    @classmethod
    def _empty_database_url_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value().strip():
            return None  # an empty value means "use the local SQLite store"
        return value

    @field_validator("github_api_base_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        return require_https_url(value)
