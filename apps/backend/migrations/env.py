"""Alembic environment configuration."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from infra2_sdk.storage import Postgres
from sqlalchemy import engine_from_config, pool

import src.counter.extension.sql  # noqa: F401  -- registers CounterTally on Base.metadata
import src.identity.extension.sql  # noqa: F401  -- registers User on Base.metadata
import src.orm_registry  # noqa: F401  -- eager-imports every model module onto Base.metadata
import src.platform.extension.sql  # noqa: F401  -- registers Outbox on Base.metadata
from src.config import settings
from src.database import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _sync_database_url() -> str:
    """Convert database URL to sync psycopg v3 URL for Alembic."""
    if settings.database_url.startswith("sqlite"):
        return settings.database_url
    return Postgres(url=settings.database_url).dsn.replace("postgresql://", "postgresql+psycopg://", 1)


config.set_main_option("sqlalchemy.url", _sync_database_url())

target_metadata = Base.metadata

# Expand/contract Step 1 (#3332): JournalAuditLog ORM was removed while production still retains the table;
# ignore physical table and index drift until Step 2 DROP TABLE runs after production deployment.
_RETIRED_OBJECTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("table", "journal_audit_log"),
        ("index", "ix_journal_audit_log_entry_id"),
    }
)


def include_object(
    _obj: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    if name is not None and (type_, name) in _RETIRED_OBJECTS:
        return False
    return True


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        include_object=include_object,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=include_object,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
