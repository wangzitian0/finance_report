"""App composition-root cross-domain composers."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from src.audit import SqlTraceRecordRepository, TraceDecisionPolicyRegistry, TraceEmitter
from src.config import settings
from src.config_app import get_effective_base_currency, get_operator_base_currency
from src.database import async_session_maker, create_session_maker_from_db
from src.extraction import (
    BROKERAGE_IMPORTABLE_STATUSES,
    BROKERAGE_POSITIONS_MISSING,
    ActiveRunExists,
    AtomicTransaction,
    BankStatementStatus,
    BrokerageImportRejectedError,
    BrokeragePositionImportService,
    ClassificationSuggestion,
    DispositionMode,
    DispositionPolicy,
    EconomicIntent,
    ParseJob,
    StatementIngestionUseCase,
    StatementPostingDependencies,
    StatementSummary,
    TransactionDirection,
    UploadedDocument,
    _brokerage_import_not_ready_reason,
    _brokerage_payload_from_persisted_extraction,
    _brokerage_payload_from_statement,
    applied_rows_the_policy_accepts,
    auto_create_posted_entries_for_statement,
    balance_sheet_booking,
    build_statement_ingestion_use_case,
    classification_suggestions,
    clear_brokerage_import_failure,
    effective_statement_transaction_filter,
    extraction_trace_policy_registry,
    general_account_name,
    get_active_run,
    get_current_statement_extraction_result,
    get_or_create_account,
    lock_statement_for_run,
    record_brokerage_import_failure,
    resolve_statement_transactions,
    settle_drafts_after_posting,
    snapshot_currencies,
    statement_disposition_policy_for_user,
    submit_classify_run as _submit_classify_run,
    submit_parse_pipeline as _submit_parse_pipeline,
)
from src.ledger import (
    Account,
    AccountNotFoundError,
    AccountType,
    JournalEntry,
    JournalEntryStatus,
    account_service,
    initialize_opening_positions,
    ledger_trace_policy_registry,
    used_currencies,
)
from src.observability import ensure_request_id, get_logger, safe_error_message
from src.platform import PreconditionFailedError, ResourceNotFoundError, ValidationFailedError
from src.portfolio import (
    InvestmentTransaction,
    InvestmentTransactionType,
    ManagedPosition,
    PositionServiceError,
    active_stock_symbols,
    position_currencies,
)
from src.pricing import (
    MarketDataScopes,
    PricingError,
    fetch_planned_freshness,
    get_exchange_rate,
    persist_fetched_freshness,
    plan_market_data_freshness,
)
from src.reconciliation import (
    NamedTransfer,
    ReconciliationMatch,
    ReconciliationStatus,
    ReviewedDispositionCommand,
    ReviewedDispositionDependencies,
    accepted_transfer_txn_ids,
    post_named_transfer_legs,
    posted_statement_source_ids,
    release_transaction_dispositions,
    submit_reviewed_disposition,
    supersede_transaction_transfer_legs,
)
from src.runtime import StorageService

logger = get_logger(__name__)

_DEFAULT_BALANCE_SHEET_CODES: dict[AccountType, tuple[str, str]] = {
    AccountType.ASSET: ("Investments (", "1310"),
    AccountType.LIABILITY: ("Loans Payable (", "2210"),
}


def compose_financial_trace_emitter(db: AsyncSession) -> TraceEmitter:
    policies = TraceDecisionPolicyRegistry(
        (*extraction_trace_policy_registry().policies, *ledger_trace_policy_registry().policies)
    )
    return TraceEmitter(SqlTraceRecordRepository(db, policies))


async def post_guided_opening_balances(
    db: AsyncSession,
    user_id: UUID,
    *,
    entry_date: date,
    balances: dict[UUID, Decimal],
    currency: str | None,
    memo: str,
) -> JournalEntry | None:
    base_currency = await get_effective_base_currency(db, user_id=user_id)
    currencies = await account_service.opening_balance_currencies(db, user_id, list(balances), currency)
    fx_rates = {
        code: await get_exchange_rate(db, code, base_currency, entry_date, lazy_load=True)
        for code in sorted(currencies - {base_currency})
    }
    return await initialize_opening_positions(
        db,
        user_id,
        entry_date=entry_date,
        balances=balances,
        currency=currency,
        fx_rates=fx_rates,
        trace_emitter=compose_financial_trace_emitter(db),
        base_currency=base_currency,
        memo=memo,
    )


async def _post_and_settle_named_transfers(
    db: AsyncSession,
    user_id: UUID,
    named: Sequence[NamedTransfer],
    suggestions: dict[UUID, ClassificationSuggestion],
    *,
    default_accepted_by: str | None = None,
    base_currency: str | None = None,
) -> int:
    if not named:
        return 0
    resolved_base = (base_currency or await get_effective_base_currency(db, user_id=user_id)).upper()
    if default_accepted_by is not None:
        accepted_lit: Literal["user", "system"] = "system" if default_accepted_by == "system" else "user"
        legs = await post_named_transfer_legs(
            db, user_id=user_id, named=list(named), accepted_by=accepted_lit, base_currency=resolved_base
        )
    else:
        legs = await post_named_transfer_legs(db, user_id=user_id, named=list(named), base_currency=resolved_base)
    classification_ids = {item.transaction.id: suggestions[item.transaction.id].classification_id for item in named}
    chosen_by_user = {item.transaction.id for item in named if item.decided_by_user}
    for leg in legs:
        settle_kwargs: dict[str, Any] = {"accepted_id": classification_ids.get(leg.atomic_txn_id)}
        if default_accepted_by is not None:
            settle_kwargs["accepted_by"] = "user" if leg.atomic_txn_id in chosen_by_user else default_accepted_by
        await settle_drafts_after_posting(db, leg.atomic_txn_id, **settle_kwargs)
    return len(legs)


async def _post_named_transfers_for_user(
    db: AsyncSession, user_id: UUID, transactions: Sequence[AtomicTransaction]
) -> int:
    suggestions = await classification_suggestions(db, [txn.id for txn in transactions])
    named = [
        NamedTransfer(
            transaction=txn,
            category=s.category,
            score=s.confidence,
            decided_by_user=s.corrected,
        )
        for txn in transactions
        if (s := suggestions.get(txn.id)) is not None and s.booking == "processing_leg"
    ]
    return await _post_and_settle_named_transfers(db, user_id, named, suggestions, default_accepted_by="system")


def compose_statement_posting_dependencies() -> StatementPostingDependencies:
    return StatementPostingDependencies(
        transfer_exclusions=accepted_transfer_txn_ids,
        fx_rate_provider=get_exchange_rate,
        fx_rate_error=PricingError,
        trace_emitter_factory=compose_financial_trace_emitter,
        disposition_mode=DispositionMode(settings.statement_disposition_mode),
        post_named_transfers=_post_named_transfers_for_user,
        release_reconciliation=lambda db, user_id, transaction_ids, reason: release_transaction_dispositions(
            db, user_id=user_id, transaction_ids=transaction_ids, reason=reason
        ),
        base_currency_resolver=lambda db, user_id: get_effective_base_currency(db, user_id=user_id),
    )


def compose_reviewed_disposition_dependencies(db: AsyncSession) -> ReviewedDispositionDependencies:
    return ReviewedDispositionDependencies(
        trace_emitter=compose_financial_trace_emitter(db),
        disposition_policy=DispositionPolicy(),
    )


async def _active_user_account(
    db: AsyncSession, account_id: UUID | None, user_id: UUID, currency: str, expected_type: AccountType | None = None
) -> Account | None:
    if account_id is None:
        return None
    acc = await db.get(Account, account_id)
    if acc is None or acc.user_id != user_id or not acc.is_active or acc.currency != currency:
        return None
    if expected_type is not None and acc.type != expected_type:
        return None
    return acc


async def _get_or_create_default_counter_account(
    db: AsyncSession,
    user_id: UUID,
    account_type: AccountType,
    currency: str,
    *,
    name: str | None = None,
    code: str | None = None,
) -> Account:
    resolved_name = name or general_account_name(account_type, currency)
    resolved_code = code
    if resolved_code is None and (prefix_and_code := _DEFAULT_BALANCE_SHEET_CODES.get(account_type)):
        if resolved_name.startswith(prefix_and_code[0]):
            resolved_code = prefix_and_code[1]
    if resolved_code is None:
        return await get_or_create_account(
            db, name=resolved_name, account_type=account_type, currency=currency, user_id=user_id
        )
    cache = db.info.setdefault("_default_account_cache", {})
    cache_key = (user_id, resolved_name, account_type, currency)
    if cache_key in cache:
        return cache[cache_key]

    async def find(session: AsyncSession) -> Account | None:
        return (
            await session.execute(
                select(Account)
                .where(
                    Account.type == account_type,
                    Account.currency == currency,
                    Account.user_id == user_id,
                    Account.is_active.is_(True),
                    or_(Account.code == resolved_code, Account.name == resolved_name),
                )
                .order_by((Account.code == resolved_code).desc(), Account.created_at, Account.id)
                .limit(1)
            )
        ).scalar_one_or_none()

    account = await account_service.find_or_create_account(
        db,
        user_id=user_id,
        find=find,
        build=lambda: Account(
            user_id=user_id, name=resolved_name, code=resolved_code, type=account_type, currency=currency
        ),
    )
    cache[cache_key] = account
    return account


def _statement_unmatched_txns_query(statement: StatementSummary, user_id: UUID):
    matched_txn = aliased(AtomicTransaction)
    matched_subq = (
        select(ReconciliationMatch.atomic_txn_id)
        .join(matched_txn, matched_txn.id == ReconciliationMatch.atomic_txn_id)
        .where(
            matched_txn.user_id == user_id,
            ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
            ReconciliationMatch.superseded_by_id.is_(None),
            ReconciliationMatch.atomic_txn_id.is_not(None),
        )
    )
    return (
        select(AtomicTransaction)
        .where(
            effective_statement_transaction_filter(user_id, statement.id),
            AtomicTransaction.id.notin_(matched_subq),
            AtomicTransaction.id.notin_(posted_statement_source_ids(user_id)),
        )
        .order_by(AtomicTransaction.id)
    )


async def account_deletion_blocker(db: AsyncSession, user_id: UUID, account_id: UUID) -> str | None:
    """Return a conflict reason if deleting an account would violate non-journal references."""
    from src.extraction import extraction_account_deletion_blocker
    from src.ledger import account_service

    return await account_service.ledger_account_deletion_blocker(
        db, user_id, account_id
    ) or await extraction_account_deletion_blocker(db, account_id)


def _suggestion_rationale(suggestion: ClassificationSuggestion) -> str:
    if suggestion.corrected:
        return f"Category corrected by the user: {suggestion.category}"
    return f"Accepted AI suggestion {suggestion.category} (score {suggestion.confidence})"


async def _has_matching_posted_investment_trade(db: AsyncSession, user_id: UUID, txn: AtomicTransaction) -> bool:
    expected = (
        InvestmentTransactionType.BUY if txn.direction == TransactionDirection.OUT else InvestmentTransactionType.SELL
    )
    stmt = (
        select(InvestmentTransaction.id)
        .join(JournalEntry, InvestmentTransaction.journal_entry_id == JournalEntry.id)
        .where(
            InvestmentTransaction.user_id == user_id,
            InvestmentTransaction.transaction_date == txn.txn_date,
            InvestmentTransaction.currency == txn.currency,
            InvestmentTransaction.transaction_type == expected,
            InvestmentTransaction.gross_amount == txn.amount,
            JournalEntry.status.in_((JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED)),
        )
        .limit(1)
    )
    return (await db.scalar(stmt)) is not None


async def _balance_sheet_disposition_for(
    db: AsyncSession, user_id: UUID, txn: AtomicTransaction, suggestion: ClassificationSuggestion
) -> tuple[EconomicIntent, Account, str, str] | None:
    booking = balance_sheet_booking(suggestion.category, txn.direction, txn.currency)
    if booking is None:
        return None
    intent, account_type, name = booking
    if suggestion.booking == "investment_trade" and await _has_matching_posted_investment_trade(db, user_id, txn):
        return None
    account = await _active_user_account(
        db, suggestion.account_id, user_id, txn.currency, account_type
    ) or await _get_or_create_default_counter_account(db, user_id, account_type, txn.currency, name=name)
    return intent, account, suggestion.category, _suggestion_rationale(suggestion)


async def _accepted_suggestion_for(
    db: AsyncSession, user_id: UUID, txn: AtomicTransaction, suggestion: ClassificationSuggestion | None
) -> tuple[EconomicIntent, Account, str, str] | None:
    if suggestion is None:
        return None
    account = await _active_user_account(db, suggestion.account_id, user_id, txn.currency)
    if account is None:
        return None
    if account.type is AccountType.INCOME and txn.direction == TransactionDirection.IN:
        intent = EconomicIntent.INCOME
    elif account.type is AccountType.EXPENSE and txn.direction == TransactionDirection.OUT:
        intent = EconomicIntent.EXPENSE
    else:
        return None
    return intent, account, suggestion.category, _suggestion_rationale(suggestion)


async def auto_fill_default_statement_dispositions(db: AsyncSession, statement: StatementSummary, user_id: UUID) -> int:
    """Accept draft AI suggestions and fill general counter accounts for the rest. No model call; an active run refuses.

    The statement lock comes first: a run start takes it before it inserts its run, so it waits for this approve, and
    the check below sees every run that committed before the lock. The approve upgrades the lock later in the same
    transaction. No run can overlap the posting and settling of the rows that follow.
    """
    if await lock_statement_for_run(db, statement.id, user_id, allowed=frozenset(BankStatementStatus)) is None:
        return 0  # the row is gone: the approve that follows reports it
    active_run = await get_active_run(db, statement.id)
    if active_run is not None:
        raise ActiveRunExists(active_run.id)
    unmatched_txns = (await db.execute(_statement_unmatched_txns_query(statement, user_id))).scalars().all()
    if not unmatched_txns:
        return 0

    dependencies = compose_reviewed_disposition_dependencies(db)
    resolved_count = 0
    accounts_cache: dict[tuple[AccountType, str], Account] = {}
    suggestions = await classification_suggestions(db, [txn.id for txn in unmatched_txns])
    left_to_posting = await applied_rows_the_policy_accepts(
        db,
        unmatched_txns,
        mode=DispositionMode(settings.statement_disposition_mode),
        policy=await statement_disposition_policy_for_user(db, user_id),
    )
    base_currency = (await get_effective_base_currency(db, user_id=user_id)).upper()
    statement_currency = (statement.currency or "").upper()
    named_transfers: list[NamedTransfer] = []

    for txn in unmatched_txns:
        if txn.id in left_to_posting:
            continue
        suggestion = suggestions.get(txn.id)
        if (
            suggestion is not None
            and suggestion.booking == "processing_leg"
            and (txn.currency or "").upper() == base_currency
            and statement_currency in {"", base_currency}
        ):
            named_transfers.append(
                NamedTransfer(
                    transaction=txn,
                    category=suggestion.category,
                    score=suggestion.confidence,
                    decided_by_user=suggestion.corrected,
                )
            )
            continue

        if suggestion is not None and suggestion.non_pnl:
            accepted = await _balance_sheet_disposition_for(db, user_id, txn, suggestion)
            if accepted is None and suggestion.booking == "investment_trade":
                await settle_drafts_after_posting(
                    db, txn.id, accepted_id=suggestion.classification_id, accepted_by="system"
                )
                continue
        else:
            accepted = await _accepted_suggestion_for(db, user_id, txn, suggestion)

        if accepted is not None:
            intent, counter_account, category, rationale = accepted
            accepted_id = suggestion.classification_id if suggestion else None
        else:
            if txn.direction == TransactionDirection.OUT:
                intent, account_type, category, rationale = (
                    EconomicIntent.EXPENSE,
                    AccountType.EXPENSE,
                    "General Expense",
                    "Auto-filled default expense",
                )
            else:
                intent, account_type, category, rationale = (
                    EconomicIntent.INCOME,
                    AccountType.INCOME,
                    "General Income",
                    "Auto-filled default income",
                )
            cache_key = (account_type, txn.currency)
            if cache_key not in accounts_cache:
                accounts_cache[cache_key] = await _get_or_create_default_counter_account(
                    db, user_id, account_type, txn.currency
                )
            counter_account = accounts_cache[cache_key]
            accepted_id = (
                suggestion.classification_id if suggestion and suggestion.booking == "processing_leg" else None
            )

        await submit_reviewed_disposition(
            db,
            transaction_id=txn.id,
            user_id=user_id,
            command=ReviewedDispositionCommand(
                intent=intent, counter_account_id=counter_account.id, category=category, rationale=rationale
            ),
            dependencies=dependencies,
            base_currency=base_currency,
        )
        await settle_drafts_after_posting(db, txn.id, accepted_id=accepted_id)
        resolved_count += 1

    resolved_count += await _post_and_settle_named_transfers(
        db, user_id, named_transfers, suggestions, base_currency=base_currency
    )
    return resolved_count


def compose_statement_ingestion_use_case(
    *, session_maker: async_sessionmaker[AsyncSession] = async_session_maker
) -> StatementIngestionUseCase:
    return build_statement_ingestion_use_case(
        session_maker=session_maker,
        content_loader=lambda storage_key: run_in_threadpool(StorageService().get_object, storage_key),
        posting_dependencies=compose_statement_posting_dependencies(),
        trace_emitter_factory=compose_financial_trace_emitter,
    )


async def submit_parse_pipeline(
    *,
    job: ParseJob,
    content: bytes,
    db: AsyncSession,
) -> asyncio.Task[None] | None:
    """L4 composition wrapper binding session maker and use-case composer for statement parsing."""
    session_maker = create_session_maker_from_db(db)
    return await _submit_parse_pipeline(
        job=job,
        content=content,
        use_case_factory=lambda: compose_statement_ingestion_use_case(session_maker=session_maker),
    )


async def submit_classify_run(run_id: UUID, *, db: AsyncSession) -> asyncio.Task[int] | None:
    """L4 composition wrapper binding session maker and posting dependencies for classification."""
    return await _submit_classify_run(
        run_id,
        session_maker=create_session_maker_from_db(db),
        posting_dependencies=compose_statement_posting_dependencies(),
    )


async def ensure_owned_account(db: AsyncSession, user_id: UUID, account_id: UUID) -> None:
    """Verify that ``account_id`` exists and belongs to ``user_id``."""
    try:
        await account_service.get_account(db, user_id, account_id)
    except AccountNotFoundError as exc:
        raise ResourceNotFoundError("Account not found") from exc


async def observed_fx_pairs(
    db: AsyncSession, user_id: UUID | None, *, include_default: bool = True, base_currency: str | None = None
) -> list[str]:
    if base_currency is None:
        # user_id=None is the all-user scope of the scheduled sync; it quotes against the operator default.
        base_currency = (
            await get_operator_base_currency(db)
            if user_id is None
            else await get_effective_base_currency(db, user_id=user_id)
        )
    base = base_currency.strip().upper()
    currencies: set[str] = {base}
    if include_default:
        currencies.add("USD" if base != "USD" else "SGD")
    for reader in (used_currencies, position_currencies, snapshot_currencies):
        currencies |= await reader(db, user_id)
    return [f"{c}/{base}" for c in sorted(currencies) if c != base]


async def market_data_scopes(db: AsyncSession) -> MarketDataScopes:
    return MarketDataScopes(
        fx_pairs=await observed_fx_pairs(db, None),
        stock_symbols=await active_stock_symbols(db, None),
    )


def _brokerage_import_end_date(payload: Mapping[str, Any] | None) -> date:
    if isinstance(payload, Mapping):
        statement = payload.get("statement")
        stmt_end = statement.get("period_end") if isinstance(statement, Mapping) else None
        raw_date = stmt_end or payload.get("period_end") or payload.get("snapshot_date")
        if isinstance(raw_date, date):
            return raw_date
        if isinstance(raw_date, str) and raw_date.strip():
            try:
                return date.fromisoformat(raw_date.strip()[:10])
            except ValueError:
                pass
    return date.today()


async def refresh_market_data_for_brokerage_import(
    db: AsyncSession, *, user_id: UUID, payload: Mapping[str, Any] | None = None
) -> None:
    """Trigger best-effort market-data freshness sync after a brokerage import write."""
    if not settings.market_data_lazy_fetch_enabled:
        return
    end_date = _brokerage_import_end_date(payload)
    try:
        fx_pairs = await observed_fx_pairs(db, user_id)
        stock_symbols = await active_stock_symbols(db, user_id)
        plan = await plan_market_data_freshness(
            db,
            fx_pairs=fx_pairs,
            stock_symbols=stock_symbols,
            end_date=end_date,
        )
        await db.rollback()
        if not plan.has_work:
            return
        fetched = await fetch_planned_freshness(plan)
        await persist_fetched_freshness(db, plan, fetched)
        await db.commit()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        if db.in_transaction():
            await db.rollback()
        logger.warning(
            "Market-data freshness sync failed during brokerage import; keeping imported positions",
            error=str(exc),
            user_id=str(user_id),
            end_date=str(end_date),
            exc_info=True,
        )


def compose_correction_callbacks() -> dict[str, Any]:
    return {
        "supersede_transfer_legs": lambda db, user_id, txn_id, reason: supersede_transaction_transfer_legs(
            db, user_id=user_id, transaction_id=txn_id, reason=reason
        ),
        "repost_approved_statement": lambda db, statement, user_id, txns: auto_create_posted_entries_for_statement(
            db,
            statement,
            user_id,
            dependencies=replace(compose_statement_posting_dependencies(), disposition_mode=DispositionMode.ENFORCE),
            transactions=txns,
        ),
    }


async def execute_statement_brokerage_import(
    db: AsyncSession,
    *,
    statement: StatementSummary,
    user_id: UUID,
    payload: Mapping[str, Any],
    source_filename: str,
    source_document_id: str,
    request_id: str,
    import_service: Any,
    audit_logger: Any,
) -> Any:
    """Import brokerage holdings for a statement, rolling back and persisting failure metadata on error."""
    statement_id = statement.id
    try:
        import_result = await import_service.import_positions(
            db,
            user_id=user_id,
            payload=payload,
            filename=source_filename,
            source_document_id=source_document_id,
        )
        if import_result.parsed_positions == 0:
            raise BrokerageImportRejectedError(
                BROKERAGE_POSITIONS_MISSING,
                "No holdings or positions were extracted from this statement. "
                "Verify the PDF contains a Holdings/Positions table, or re-run extraction with hints.",
            )
        if statement.account_id is None and import_result.account_id is not None:
            statement.account_id = import_result.account_id
        await clear_brokerage_import_failure(db, statement_id=statement_id, user_id=user_id)
        await db.commit()
    except Exception as exc:
        is_rejected = isinstance(exc, BrokerageImportRejectedError | PositionServiceError)
        (audit_logger.warning if is_rejected else audit_logger.exception)(
            "statement.brokerage_import.failed",
            audit_event="statement.brokerage_import.failed",
            request_id=request_id,
            statement_id=str(statement_id),
            phase="brokerage_import_failed",
            error_type=type(exc).__name__,
            safe_error_message=safe_error_message(str(exc)),
        )
        await db.rollback()
        try:
            await record_brokerage_import_failure(
                db,
                statement_id=statement_id,
                user_id=user_id,
                request_id=request_id,
                reason=exc.message
                if isinstance(exc, BrokerageImportRejectedError)
                else (str(exc) if is_rejected else None),
            )
            await db.commit()
        except Exception as record_exc:  # noqa: BLE001
            await db.rollback()
            audit_logger.warning(
                "statement.brokerage_import.failure_not_recorded",
                request_id=request_id,
                statement_id=str(statement_id),
                error_type=type(record_exc).__name__,
            )
        if isinstance(exc, PositionServiceError):
            raise PreconditionFailedError(str(exc)) from exc
        raise
    await refresh_market_data_for_brokerage_import(db, user_id=user_id, payload=payload)
    return import_result


async def known_user_asset_identifiers(
    db: AsyncSession,
    user_id: UUID,
    requested_assets: Collection[str],
) -> set[str]:
    """Return the subset of *requested_assets* present in the user's managed positions."""
    if not requested_assets:
        return set()
    rows = await db.scalars(
        select(ManagedPosition.asset_identifier).where(
            ManagedPosition.user_id == user_id,
            ManagedPosition.asset_identifier.in_(requested_assets),
        )
    )
    return set(rows.all())


async def import_statement_brokerage_positions(
    db: AsyncSession,
    *,
    statement_id: UUID,
    user_id: UUID,
    import_service: BrokeragePositionImportService,
    audit_logger: Any,
) -> dict[str, Any]:
    """Import portfolio positions from a parsed brokerage statement."""
    statement = (
        await db.execute(
            select(StatementSummary).where(
                StatementSummary.id == statement_id,
                StatementSummary.user_id == user_id,
                StatementSummary.status != BankStatementStatus.RETIRED,
            )
        )
    ).scalar_one_or_none()
    if statement is None:
        raise ResourceNotFoundError("Statement not found")

    transactions = await resolve_statement_transactions(db, statement)
    if statement.status not in BROKERAGE_IMPORTABLE_STATUSES:
        raise ValidationFailedError(_brokerage_import_not_ready_reason(statement, len(transactions)))

    uploaded_document: UploadedDocument | None = None
    if statement.uploaded_document_id is not None:
        doc = await db.get(UploadedDocument, statement.uploaded_document_id)
        if doc is not None and doc.user_id == user_id:
            uploaded_document = doc
    if uploaded_document is None:
        uploaded_document = (
            await db.execute(
                select(UploadedDocument).where(
                    UploadedDocument.user_id == user_id,
                    UploadedDocument.file_hash == statement.file_hash,
                )
            )
        ).scalar_one_or_none()

    source_filename = uploaded_document.original_filename if uploaded_document else statement.file_hash
    current_result = (
        await get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement.id, statement=statement
        )
        if statement.current_extraction_result_id is not None
        else None
    )
    payload = _brokerage_payload_from_persisted_extraction(
        statement=statement,
        uploaded_document=uploaded_document,
        extraction_result=current_result,
    ) or _brokerage_payload_from_statement(statement, transactions)
    request_id = ensure_request_id()
    captured_statement_id = statement.id
    initial_account_id = statement.account_id
    source_document_id = str(statement.uploaded_document_id or captured_statement_id)
    audit_logger.info(
        "statement.brokerage_import.started",
        audit_event="statement.brokerage_import.started",
        request_id=request_id,
        statement_id=str(captured_statement_id),
        phase="brokerage_import_started",
        broker=statement.institution,
        parsed_positions=len(transactions),
    )
    import_result = await execute_statement_brokerage_import(
        db,
        statement=statement,
        user_id=user_id,
        payload=payload,
        source_filename=source_filename,
        source_document_id=source_document_id,
        request_id=request_id,
        import_service=import_service,
        audit_logger=audit_logger,
    )
    audit_logger.info(
        "statement.brokerage_import.completed",
        audit_event="statement.brokerage_import.completed",
        request_id=request_id,
        statement_id=str(captured_statement_id),
        phase="brokerage_import_completed",
        broker=import_result.broker,
        parsed_positions=import_result.parsed_positions,
        created_atomic_positions=import_result.created_atomic_positions,
        existing_atomic_positions=import_result.existing_atomic_positions,
        reconcile_created=import_result.reconcile_created,
        reconcile_updated=import_result.reconcile_updated,
        reconcile_disposed=import_result.reconcile_disposed,
    )
    return {**import_result.__dict__, "account_id": initial_account_id or import_result.account_id}


async def import_payload_brokerage_positions(
    db: AsyncSession,
    *,
    user_id: UUID,
    payload: dict[str, Any],
    filename: str | None,
    source_document_id: str | None,
    import_service: BrokeragePositionImportService,
) -> dict[str, Any]:
    """Import brokerage positions from a raw payload, commit, then refresh market data."""
    result = await import_service.import_positions(
        db,
        user_id=user_id,
        payload=payload,
        filename=filename,
        source_document_id=source_document_id,
    )
    await db.commit()
    await refresh_market_data_for_brokerage_import(db, user_id=user_id, payload=payload)
    return dict(result.__dict__)
