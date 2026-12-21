"""Database configuration and session management."""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy import event
from sqlalchemy.orm import DeclarativeBase, ORMExecuteState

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


_SHARED_READS_KEY = "database.shared_session_reads"


def _read_key(state: ORMExecuteState) -> tuple[Any, ...] | None:
    """The identity of a plain SELECT (statement shape, bound values, parameters), else ``None``."""
    if (
        not state.is_select
        or state.is_column_load
        or state.is_relationship_load
        or state.execution_options.get("populate_existing")
        or state.execution_options.get("yield_per")
    ):
        return None
    cache_key = state.statement._generate_cache_key()
    if cache_key is None:
        return None
    return (
        cache_key.key,
        repr([bind.effective_value for bind in cache_key.bindparams]),
        repr(state.parameters),
    )


@asynccontextmanager
async def shared_session_reads(db: AsyncSession) -> AsyncIterator[None]:
    """Run one statement per distinct SELECT for a block of reads on one session.

    A read model that composes several reports runs the same SELECT many times with the same
    values (managed positions 8 times, accounts 3 times in one readiness call; #3479). In the
    block an identical SELECT on the session returns the result of its first run. Any write
    statement or flush of a pending change on the session drops every stored result, so a read
    after a write queries again. Use it only around reads that do not need to see a commit of
    another session made inside the block. A nested block reuses the outer one.
    """
    session = db.sync_session
    if _SHARED_READS_KEY in session.info:
        yield
        return
    reads: dict[tuple[Any, ...], Any] = {}
    session.info[_SHARED_READS_KEY] = reads

    def _serve(state: ORMExecuteState) -> Any:
        pending = state.session
        if not state.is_select or pending.new or pending.dirty or pending.deleted:
            # A write, or a pending change that the autoflush of this statement is about to flush.
            reads.clear()
            return None
        key = _read_key(state)
        if key is None:
            return None
        if (frozen := reads.get(key)) is not None:
            return frozen()
        frozen = state.invoke_statement().freeze()
        reads[key] = frozen
        return frozen()

    def _drop_on_flush(_session: Any, _flush_context: Any) -> None:
        reads.clear()

    event.listen(session, "do_orm_execute", _serve)
    event.listen(session, "after_flush", _drop_on_flush)
    try:
        yield
    finally:
        event.remove(session, "after_flush", _drop_on_flush)
        event.remove(session, "do_orm_execute", _serve)
        session.info.pop(_SHARED_READS_KEY, None)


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
