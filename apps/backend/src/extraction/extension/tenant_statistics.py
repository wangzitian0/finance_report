"""Refresh the planner statistics of the tenant tables after a file went into the books (#2629, #2970)."""

from __future__ import annotations

import asyncio
import os

from infra2_sdk.config import EnvironmentTier
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import settings
from src.database import async_session_maker, get_test_session_maker
from src.observability import get_logger, safe_error_message
from src.runtime import resolve_tier_or_production

logger = get_logger(__name__)

TENANT_ANALYZE_TABLES: tuple[str, ...] = (
    "journal_entries",
    "journal_lines",
    "atomic_transactions",
    "trace_records",
    "statement_summaries",
)


# A refresh waits at most this long for a table lock, and runs at most this long (#2970).
TENANT_STATISTICS_LOCK_TIMEOUT = "2s"
TENANT_STATISTICS_STATEMENT_TIMEOUT = "20s"
# The background task waits this long after each run before it reads the request flag again.
TENANT_STATISTICS_MIN_GAP_SECONDS = 10.0

# The single background task of this process. The module holds it, so the event loop cannot drop it.
_refresh_task: asyncio.Task[None] | None = None
# Set by each request. The task clears it when a run starts, so one flag value stands for any number of requests.
_refresh_requested = False


async def analyze_tenant_tables(session_maker: async_sessionmaker[AsyncSession]) -> None:
    """Run one bounded ``ANALYZE`` of the core tenant tables in a session of its own (#2629, #2970).

    ``SET LOCAL`` ends the lock wait and the run at the two timeouts. A failure raises to the caller,
    which is the background task and not a request.
    """
    tables_sql = ", ".join(TENANT_ANALYZE_TABLES)
    async with session_maker() as session:
        await session.execute(text(f"SET LOCAL lock_timeout = '{TENANT_STATISTICS_LOCK_TIMEOUT}'"))
        await session.execute(text(f"SET LOCAL statement_timeout = '{TENANT_STATISTICS_STATEMENT_TIMEOUT}'"))
        await session.execute(text(f"ANALYZE {tables_sql}"))
        await session.commit()


async def _refresh_tenant_statistics() -> None:
    """Run refreshes while a request is pending, then end. A failure is logged and never raised."""
    global _refresh_task, _refresh_requested
    try:
        while _refresh_requested:
            _refresh_requested = False
            try:
                await analyze_tenant_tables(get_test_session_maker() or async_session_maker)
            except (SQLAlchemyError, OSError, TimeoutError) as exc:
                logger.warning(
                    "statement.statistics_refresh.failed",
                    error_type=type(exc).__name__,
                    error=safe_error_message(exc),
                )
            await asyncio.sleep(TENANT_STATISTICS_MIN_GAP_SECONDS)
    finally:
        if _refresh_task is asyncio.current_task():
            _refresh_task = None


def request_tenant_statistics_refresh(db: AsyncSession) -> None:
    """Request a refresh of the planner statistics of the core tenant tables and return at once (#2629, #2970).

    Planner statistics of a newly loaded user are stale, so a statement can run 4,000 times slower
    until the next refresh. One background task per process runs the refreshes. A request that arrives
    during a run causes exactly one more run. The ``testing`` environment and other dialects than
    PostgreSQL make no request.
    """
    global _refresh_task, _refresh_requested
    if resolve_tier_or_production(os.environ.get("ENVIRONMENT") or settings.environment) is EnvironmentTier.LOCAL_TEST:
        return
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    _refresh_requested = True
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(_refresh_tenant_statistics())
