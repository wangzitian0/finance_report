"""Statement Stage-1 workflow contracts.

Service-level orchestration for the Stage-1 state transition (approve/reject),
flushing changes so the request/session boundary owns commit and rollback.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import replace
from uuid import UUID

from infra2_sdk.config import EnvironmentTier
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import settings
from src.database import async_session_maker, get_test_session_maker
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.base.types import StatementPostingOutcome, StatementPostingStatus
from src.extraction.extension.statement_posting import (
    StatementPostingDependencies,
    auto_create_posted_entries_for_statement,
    ledger_covered_txn_ids,
    mark_statement_economic_review_required,
    reconcile_statement_custody_chains,
    settle_transfers_after_change,
    release_statement_ledger_effects,
    resolve_statement_base_currency,
    try_auto_post_statement_opening_balance,
)
from src.extraction.extension.statement_validation import (
    approve_statement_with_transactions,
    reject_statement,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountLike
from src.observability import get_logger, safe_error_message
from src.runtime import resolve_tier_or_production

logger = get_logger(__name__)

# The review reason of a statement that holds a row whose entry a person voided and has not decided again.
VOIDED_ROW_REVIEW_REASON = "voided_transaction_needs_decision"

TENANT_ANALYZE_TABLES: tuple[str, ...] = (
    "journal_entries",
    "journal_lines",
    "atomic_transactions",
    "reconciliation_matches",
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


class _ApprovalRefused(Exception):
    """Internal signal that takes back what an approval filled and posted before it was refused."""


async def approve_statement_workflow(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    dependencies: StatementPostingDependencies,
    preloaded_bank_account: AccountLike | None = None,
    base_currency: str | None = None,
    expected_source_result_digest: str | None = None,
    fill_default_categories: Callable[[], Awaitable[int]] | None = None,
) -> StatementPostingOutcome:
    """Approve a PARSED statement and post its journal entries as one committed unit.

    Owns the PARSED→APPROVED transition, the auto-posting of journal entries, and
    the single ``commit`` that makes them durable together. The refresh of the planner statistics
    is requested after that commit and runs in the background (#2970).
    Domain errors (``ValueError``) propagate uncommitted so the caller can map
    them to HTTP 400 (and roll back the surrounding session). A completed
    economic plan returns ``POSTED``; an incomplete plan is committed back to
    pending review and returns ``REVIEW_REQUIRED``. It posts nothing: a row of a
    statement that waits would count beside the same row of an approved one.

    ``fill_default_categories`` posts the rows that nobody has placed, and answers with their number. A row that a
    void released and that nobody has decided again is no such row: the approval is then refused.
    """
    resolved_base_currency = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    try:
        # Only what was filled has to be taken back: the posting undoes its own work when it is refused.
        async with db.begin_nested() if fill_default_categories is not None else nullcontext():
            filled = await fill_default_categories() if fill_default_categories is not None else 0
            statement, transactions = await approve_statement_with_transactions(
                db,
                statement_id,
                user_id,
                expected_source_result_digest=expected_source_result_digest,
                released_by_a_person=dependencies.void_released_txn_ids,
            )
            waiting: set[UUID] = set()
            if fill_default_categories is not None:
                txn_ids = [txn.id for txn in transactions]
                released = await dependencies.void_released_txn_ids(db, txn_ids)
                waiting = set(released) - await ledger_covered_txn_ids(db, user_id, txn_ids, dependencies)
            if waiting:
                outcome = StatementPostingOutcome(
                    status=StatementPostingStatus.REVIEW_REQUIRED,
                    created_count=0,
                    review_reasons=(VOIDED_ROW_REVIEW_REASON,),
                )
            else:
                outcome = await auto_create_posted_entries_for_statement(
                    db,
                    statement,
                    user_id,
                    dependencies=dependencies,
                    transactions=transactions,
                    preloaded_bank_account=preloaded_bank_account,
                    base_currency=resolved_base_currency,
                )
            if filled and outcome.status is StatementPostingStatus.REVIEW_REQUIRED:
                raise _ApprovalRefused
    except _ApprovalRefused:
        await db.refresh(statement)
        filled = 0
    if outcome.status is StatementPostingStatus.REVIEW_REQUIRED:
        await mark_statement_economic_review_required(db, statement, outcome.review_reasons)
    outcome = replace(outcome, created_count=outcome.created_count + filled)
    if outcome.status is not StatementPostingStatus.REVIEW_REQUIRED:
        await try_auto_post_statement_opening_balance(
            db,
            statement,
            user_id,
            dependencies=dependencies,
            base_currency=resolved_base_currency,
        )
    await settle_transfers_after_change(db, user_id, dependencies=dependencies, base_currency=resolved_base_currency)
    await db.commit()
    request_tenant_statistics_refresh(db)
    return outcome


async def reject_statement_workflow(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
    *,
    reason: str | None = None,
    dependencies: StatementPostingDependencies | None = None,
    base_currency: str | None = None,
) -> StatementSummary:
    """Reject a PARSED statement and flush the transition, returning the refreshed row.

    Owns the PARSED→REJECTED transition, releasing ledger/statement-chain effects
    before flushing so the caller's transaction boundary commits atomically.
    """
    # The reject changes the status, so the status before the reject decides which statements keep a shared row.
    # A missing statement gives None here, and ``reject_statement`` reports it.
    status_before = (
        await db.execute(
            select(StatementSummary.status)
            .where(StatementSummary.id == statement_id, StatementSummary.user_id == user_id)
            .with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    statement = await reject_statement(db, statement_id, user_id, reason=reason)
    # A reject of an APPROVED statement keeps a row only for another APPROVED statement.
    # Any other reject keeps a row for every statement that is not RETIRED and not REJECTED (#2888).
    resolved_base_currency = await resolve_statement_base_currency(
        db, user_id, base_currency=base_currency, dependencies=dependencies
    )
    await release_statement_ledger_effects(
        db,
        statement,
        user_id,
        was_approved=status_before == BankStatementStatus.APPROVED,
        reason=reason or "Statement rejected",
        dependencies=dependencies,
        base_currency=resolved_base_currency,
    )
    await reconcile_statement_custody_chains(
        db,
        statement=statement,
        user_id=user_id,
        dependencies=dependencies,
        base_currency=resolved_base_currency,
    )
    await settle_transfers_after_change(db, user_id, dependencies=dependencies, base_currency=resolved_base_currency)
    await db.flush()
    await db.refresh(statement)
    return statement
