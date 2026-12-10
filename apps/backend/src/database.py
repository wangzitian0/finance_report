"""Database configuration and session management."""

from collections.abc import AsyncGenerator
from typing import cast

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from src.config import settings


class Base(DeclarativeBase):
    """SQLAlchemy declarative base."""

    pass


def pool_options(url: str) -> dict[str, object]:
    """The pool options of the app engine for the database `url`.

    The pool keeps `db_pool_size` connections open. It closes each connection above that size when its
    request ends, and the next burst opens it again: a new connection costs CPU in the app and in Postgres
    (#3347). Thus the default overflow is 0. SQLite (used in tests) does not accept the two size options.
    """
    options: dict[str, object] = {"pool_pre_ping": True}
    if not url.startswith("sqlite"):
        options["pool_size"] = settings.db_pool_size
        options["max_overflow"] = settings.db_pool_max_overflow
        options["connect_args"] = {
            "command_timeout": 30,
            "server_settings": {
                "statement_timeout": "30000",
                "lock_timeout": "15000",
                "idle_in_transaction_session_timeout": "60000",
            },
        }
    return options


def create_app_engine(url: str, **options: object) -> AsyncEngine:
    """Create an async engine of the app. The app and the test fixtures build every engine here.

    `hide_parameters=True` keeps the SQL parameters out of every error text, and no caller can turn it off. A
    failed insert of a run holds the hints of the run in its parameters, and telemetry logs the error text.
    """
    return create_async_engine(url, **{"echo": settings.debug, **options, "hide_parameters": True})


engine = create_app_engine(settings.database_url, **pool_options(settings.database_url))

async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

# Test hook to override session maker
_test_session_maker = None


def set_test_session_maker(
    maker: async_sessionmaker[AsyncSession] | None,
) -> async_sessionmaker[AsyncSession] | None:
    """Set test session maker and return the previous value.

    Args:
        maker: New session maker to use for tests, or None to clear

    Returns:
        Previous session maker value
    """
    global _test_session_maker
    previous = _test_session_maker
    _test_session_maker = maker
    return previous


def get_test_session_maker() -> async_sessionmaker[AsyncSession] | None:
    """Get current test session maker.

    Returns:
        Current test session maker, or None if not set
    """
    return _test_session_maker


def create_session_maker_from_db(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Create a new session maker sharing the same engine as the provided session.

    This is essential for background tasks to get a fresh session using the same
    database bind, which is particularly important during tests where the session
    might be bound to a specific test transaction.
    """
    bind = db.bind or db.get_bind()
    async_engine: AsyncEngine | None
    if isinstance(bind, AsyncEngine):
        async_engine = bind
    else:
        async_engine = cast(
            AsyncEngine | None,
            getattr(bind, "_async_engine", None) or getattr(bind, "async_engine", None),
        )

    if not isinstance(async_engine, AsyncEngine):
        if _test_session_maker is not None:
            # Test-only fallback: When background tasks spawn during tests and can't
            # extract engine from the transaction-bound test session, use the test
            # session maker that was set up by conftest fixtures. This ensures
            # background tasks access the same test database.
            # Production code never sets _test_session_maker, so this path is unused.
            return _test_session_maker
        raise RuntimeError("Async engine unavailable for session maker creation")

    return async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


def get_session_maker() -> async_sessionmaker[AsyncSession]:
    """Return the active async session maker for short-lived explicit transactions."""
    return _test_session_maker or async_session_maker


AUTH_REUSABLE_DB_STATE_KEY = "_auth_reusable_db"


async def get_db(request: Request = cast(Request, None)) -> AsyncGenerator[AsyncSession, None]:
    """Dependency for read-write database session (commits on clean exit, rolls back on error)."""
    maker = get_session_maker()
    async with maker() as session:
        previous = getattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, None) if request is not None else None
        if request is not None:
            setattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, session)
        try:
            yield session
            if isinstance(session, AsyncSession) and session.in_transaction():
                await session.commit()
        except Exception:
            if isinstance(session, AsyncSession) and session.in_transaction():
                await session.rollback()
            raise
        finally:
            if request is not None:
                setattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, previous)
            await session.close()


async def get_db_readonly(request: Request = cast(Request, None)) -> AsyncGenerator[AsyncSession, None]:
    """Dependency for read-only database session (rolls back instead of committing)."""
    maker = get_session_maker()
    async with maker() as session:
        previous = getattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, None) if request is not None else None
        if request is not None:
            setattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, session)
        try:
            yield session
        finally:
            if request is not None:
                setattr(request.state, AUTH_REUSABLE_DB_STATE_KEY, previous)
            if isinstance(session, AsyncSession) and session.in_transaction():
                await session.rollback()
            await session.close()


async def init_db() -> None:
    """
    Database initialization is handled by the container entrypoint
    via Alembic migrations. This ensures consistency across all
    environments and prevents schema-code mismatch.
    """
    from src.observability import get_logger

    logger = get_logger(__name__)
    logger.info("Database initialized (schema managed by migrations)")


def split_postgresql_ddl(sql: str) -> tuple[str, ...]:
    """Split PostgreSQL DDL script by semicolon while respecting $$ dollar quotes."""
    statements: list[str] = []
    start = 0
    in_dollar_quote = False
    index = 0

    while index < len(sql):
        if sql.startswith("$$", index):
            in_dollar_quote = not in_dollar_quote
            index += 2
            continue

        if sql[index] == ";" and not in_dollar_quote:
            statement = sql[start : index + 1].strip()
            if statement:
                statements.append(statement)
            start = index + 1

        index += 1

    trailing = sql[start:].strip()
    if trailing:
        statements.append(trailing)
    return tuple(statements)
