"""Alembic environment: applies migrations to the PostgreSQL database.

The URL comes only from REPO_AGENT_DATABASE_URL (via Settings), never from
alembic.ini. Alembic runs on SQLAlchemy, so the psycopg 3 driver is named
explicitly in the SQLAlchemy URL.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from repo_agent.config import Settings

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = None  # migrations are written by hand; no autogenerate


def _database_url() -> str:
    secret = Settings().database_url
    if secret is None or not secret.get_secret_value():
        raise RuntimeError("REPO_AGENT_DATABASE_URL is not set")
    raw = secret.get_secret_value()
    if raw.startswith("postgresql://"):
        return raw.replace("postgresql://", "postgresql+psycopg://", 1)
    raise RuntimeError("REPO_AGENT_DATABASE_URL must be a postgresql:// URL")


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
