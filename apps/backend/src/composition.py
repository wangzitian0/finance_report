"""Thin L4 composition-root wiring across carved domain packages."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID

from fastapi.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import SqlTraceRecordRepository, TraceDecisionPolicyRegistry, TraceEmitter
from src.book import Category, ask_payers, payer, rebuild, say, settle_accounts, subject
from src.config import settings
from src.database import async_session_maker, create_session_maker_from_db
from src.extraction import (
    DispositionMode,
    DispositionPolicy,
    ParseJob,
    StatementIngestionUseCase,
    StatementPostingDependencies,
    StatementPostingOutcome,
    TransactionDirection,
    auto_create_posted_entries_for_statement,
    build_statement_ingestion_use_case,
    extraction_trace_policy_registry,
    settle_transfers_after_change,
    snapshot_currencies,
    submit_classify_run as _ext_submit_classify_run,
    submit_parse_pipeline as _ext_submit_parse_pipeline,
)
from src.extraction.orm.layer2 import AtomicTransaction
from src.identity import get_effective_base_currency, get_operator_base_currency
from src.ledger import (
    JournalEntryLike,
    account_service,
    initialize_opening_positions,
    ledger_trace_policy_registry,
    used_currencies,
)
from src.portfolio import active_stock_symbols, cleanup_positions_after_snapshot_release, position_currencies
from src.portfolio import known_user_asset_identifiers as known_user_asset_identifiers
from src.pricing import MarketDataScopes, PricingError, fetch_planned_freshness, get_exchange_rate
from src.pricing import refresh_market_data_for_scopes
from src.reconciliation import (
    ReviewedDispositionDependencies,
    accepted_transfer_txn_ids,
    orchestrate_statement_disposition,
    post_named_transfers_for_user,
    release_transaction_dispositions,
    settle_transfers_of_book,
    supersede_transaction_transfer_legs,
    void_released_txn_ids,
)
from src.runtime import StorageService


def compose_financial_trace_emitter(db: AsyncSession) -> TraceEmitter:
    policies = (*extraction_trace_policy_registry().policies, *ledger_trace_policy_registry().policies)
    return TraceEmitter(SqlTraceRecordRepository(db, TraceDecisionPolicyRegistry(policies)))


async def prefetch_guided_opening_balance_fx(
    session_maker: async_sessionmaker[AsyncSession],
    user_id: UUID,
    *,
    entry_date: date,
    balances: dict[UUID, Decimal],
    currency: str | None,
) -> tuple[str, dict[str, Decimal]]:
    """Resolve user base currency and prefetch opening-balance FX rates outside any write transaction."""
    async with session_maker() as read_db:
        base_currency = await get_effective_base_currency(read_db, user_id=user_id)
        currencies = await account_service.opening_balance_currencies(read_db, user_id, list(balances), currency)
        await read_db.rollback()

    prefetched: dict[str, Decimal] = {}
    for currency_code in sorted(currencies - {base_currency}):
        async with session_maker() as fx_db:
            prefetched[currency_code] = await get_exchange_rate(
                fx_db, currency_code, base_currency, entry_date, lazy_load=True
            )
            if fx_db.in_transaction():
                await fx_db.commit()
    return base_currency, prefetched


async def post_guided_opening_balances(
    db: AsyncSession,
    user_id: UUID,
    *,
    entry_date: date,
    balances: dict[UUID, Decimal],
    currency: str | None,
    memo: str,
    fx_rates: Mapping[str, Decimal] | None = None,
    base_currency: str | None = None,
) -> JournalEntryLike | None:
    resolved_base = base_currency or await get_effective_base_currency(db, user_id=user_id)
    if fx_rates is None:
        caller_in_tx = db.in_transaction()
        currencies = await account_service.opening_balance_currencies(db, user_id, list(balances), currency)
        foreign = sorted(currencies - {resolved_base})
        if foreign and not caller_in_tx:
            await db.rollback()
        resolved_fx_rates = {
            c: await get_exchange_rate(db, c, resolved_base, entry_date, lazy_load=True) for c in foreign
        }
    else:
        resolved_fx_rates = dict(fx_rates)
    return await initialize_opening_positions(
        db,
        user_id,
        entry_date=entry_date,
        balances=balances,
        currency=currency,
        fx_rates=resolved_fx_rates,
        trace_emitter=compose_financial_trace_emitter(db),
        base_currency=resolved_base,
        memo=memo,
    )


def compose_statement_posting_dependencies(
    disposition_mode: DispositionMode | None = None,
) -> StatementPostingDependencies:
    return StatementPostingDependencies(
        transfer_exclusions=accepted_transfer_txn_ids,
        void_released_txn_ids=void_released_txn_ids,
        fx_rate_provider=get_exchange_rate,
        fx_rate_error=PricingError,
        trace_emitter_factory=compose_financial_trace_emitter,
        disposition_mode=disposition_mode or DispositionMode(settings.statement_disposition_mode),
        post_named_transfers=post_named_transfers_for_user,
        release_reconciliation=lambda db, uid, tids, rsn: release_transaction_dispositions(
            db, user_id=uid, transaction_ids=tids, reason=rsn
        ),
        release_positions=lambda db, uid, affected: cleanup_positions_after_snapshot_release(
            db, user_id=uid, affected_assets=affected
        ),
        base_currency_resolver=lambda db, uid: get_effective_base_currency(db, user_id=uid),
        disposition_orchestrator=orchestrate_statement_disposition,
        settle_transfers=lambda db, uid, base: settle_transfers_of_book(db, uid, base_currency=base),
        rebuild_book=rebuild if settings.book_from_rows else None,
        ask_payers=ask_payers if settings.book_from_rows else None,
        settle_accounts=settle_accounts if settings.book_from_rows else None,
    )


def compose_reviewed_disposition_dependencies(db: AsyncSession) -> ReviewedDispositionDependencies:
    return ReviewedDispositionDependencies(
        trace_emitter=compose_financial_trace_emitter(db), disposition_policy=DispositionPolicy()
    )


def compose_statement_ingestion_use_case(
    *, session_maker: async_sessionmaker[AsyncSession] = async_session_maker
) -> StatementIngestionUseCase:
    return build_statement_ingestion_use_case(
        session_maker=session_maker,
        content_loader=lambda key: run_in_threadpool(StorageService().get_object, key),
        posting_dependencies=compose_statement_posting_dependencies(),
        trace_emitter_factory=compose_financial_trace_emitter,
    )


async def submit_parse_pipeline(*, job: ParseJob, content: bytes, db: AsyncSession) -> asyncio.Task[None] | None:
    sm = create_session_maker_from_db(db)
    return await _ext_submit_parse_pipeline(
        job=job, content=content, use_case_factory=lambda: compose_statement_ingestion_use_case(session_maker=sm)
    )


async def submit_classify_run(run_id: UUID, *, db: AsyncSession) -> asyncio.Task[int] | None:
    return await _ext_submit_classify_run(
        run_id,
        session_maker=create_session_maker_from_db(db),
        posting_dependencies=compose_statement_posting_dependencies(),
    )


async def observed_fx_pairs(
    db: AsyncSession, user_id: UUID | None, *, include_default: bool = True, base_currency: str | None = None
) -> list[str]:
    base_raw = base_currency or await (
        get_operator_base_currency(db) if user_id is None else get_effective_base_currency(db, user_id=user_id)
    )
    base = base_raw.strip().upper()
    currencies = {base} | ({"USD" if base != "USD" else "SGD"} if include_default else set())
    for reader in (used_currencies, position_currencies, snapshot_currencies):
        currencies |= await reader(db, user_id)
    return [f"{c}/{base}" for c in sorted(currencies) if c != base]


async def market_data_scopes(db: AsyncSession) -> MarketDataScopes:
    return MarketDataScopes(
        fx_pairs=await observed_fx_pairs(db, None), stock_symbols=await active_stock_symbols(db, None)
    )


async def refresh_market_data_for_brokerage_import(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    user_id: UUID,
    payload: Mapping[str, Any] | None = None,
) -> None:
    if settings.market_data_lazy_fetch_enabled:

        async def _load_scopes(read_db: AsyncSession) -> tuple[list[str], list[str]]:
            return (
                await observed_fx_pairs(read_db, user_id),
                await active_stock_symbols(read_db, user_id),
            )

        await refresh_market_data_for_scopes(
            session_maker,
            scope_loader=_load_scopes,
            payload=payload,
            user_id=user_id,
            fetcher=fetch_planned_freshness,
        )


async def rebuild_book(db: AsyncSession, user_id: UUID) -> None:
    """The last step of each change by hand: an entry, an opening balance, a category or the base currency."""
    if settings.book_from_rows:
        await rebuild(db, user_id)


async def keep_correction(db: AsyncSession, user_id: UUID, transaction_id: UUID, category: str) -> None:
    """A category given on a row that waits for approval is the word of the person on its payer."""
    if not settings.book_from_rows:
        return
    txn = await db.get(AtomicTransaction, transaction_id)
    name = subject((payer(txn.description), txn.direction is TransactionDirection.IN))
    if await say(db, user_id, name, Category(category)):
        await rebuild(db, user_id)


async def settle_transfers(db: AsyncSession, user_id: UUID, *, base_currency: str | None = None) -> None:
    """The last step of each operation that posts or voids a row, or changes which rows have a pair."""
    await settle_transfers_after_change(
        db, user_id, dependencies=compose_statement_posting_dependencies(), base_currency=base_currency
    )


async def _supersede_transfer_legs(db: AsyncSession, user_id: UUID, transaction_id: UUID, reason: str) -> None:
    await supersede_transaction_transfer_legs(db, user_id=user_id, transaction_id=transaction_id, reason=reason)


def compose_decision_callbacks() -> dict[str, Any]:
    async def settle(db: AsyncSession, user_id: UUID, base_currency: str) -> None:
        await settle_transfers(db, user_id, base_currency=base_currency)

    return {"supersede_transfer_legs": _supersede_transfer_legs, "settle": settle}


def compose_correction_callbacks() -> dict[str, Any]:
    # A correction posts a booked row again, so it does not ask again whether the row is a hand-recorded payment.
    deps = replace(
        compose_statement_posting_dependencies(DispositionMode.ENFORCE),
        disposition_orchestrator=partial(orchestrate_statement_disposition, compare_with_hand_entries=False),
    )

    async def repost(db: AsyncSession, stmt: Any, uid: UUID, txns: list[Any]) -> StatementPostingOutcome:
        outcome = await auto_create_posted_entries_for_statement(db, stmt, uid, dependencies=deps, transactions=txns)
        await settle_transfers(db, uid)
        return outcome

    return {
        "supersede_transfer_legs": _supersede_transfer_legs,
        "repost_approved_statement": repost,
    }
