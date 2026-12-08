"""Reconciliation-owned auto-fill and named-transfer disposition orchestration."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import TraceDecisionPolicyRegistry, TraceEmitter, SqlTraceRecordRepository
from src.config import settings
from src.extraction import (
    ActiveRunExists,
    AtomicTransactionView,
    BankStatementStatus,
    DispositionMode,
    DispositionPolicy,
    EconomicIntent,
    StatementSummaryView,
    TransactionDirection,
    extraction_trace_policy_registry,
    get_active_run,
    list_effective_atomic_transactions,
    list_user_atomic_transaction_ids,
    lock_statement_for_run,
    statement_disposition_policy_for_user,
)
from src.identity import get_effective_base_currency
from src.ledger import (
    AccountLike,
    AccountType,
    account_service,
    get_account_by_id,
    ledger_trace_policy_registry,
)
from src.portfolio import has_matching_posted_investment_trade
from src.reconciliation.extension.disposition_orchestrator import (
    NamedTransfer,
    applied_rows_the_policy_accepts,
    post_named_transfer_legs,
)
from src.reconciliation.extension.repository import posted_statement_source_ids
from src.reconciliation.extension.reviewed_disposition import (
    ReviewedDispositionCommand,
    ReviewedDispositionDependencies,
    submit_reviewed_disposition,
)
from src.reconciliation.extension.transaction_classification import (
    ClassificationSuggestion,
    balance_sheet_booking,
    classification_suggestions,
    settle_drafts_after_posting,
)
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus


def _compose_trace_emitter(db: AsyncSession) -> TraceEmitter:
    policies = TraceDecisionPolicyRegistry(
        (*extraction_trace_policy_registry().policies, *ledger_trace_policy_registry().policies)
    )
    return TraceEmitter(SqlTraceRecordRepository(db, policies))


def _compose_reviewed_disposition_dependencies(db: AsyncSession) -> ReviewedDispositionDependencies:
    return ReviewedDispositionDependencies(
        trace_emitter=_compose_trace_emitter(db),
        disposition_policy=DispositionPolicy(),
    )


async def _active_user_account(
    db: AsyncSession, account_id: UUID | None, user_id: UUID, currency: str, expected_type: AccountType | None = None
) -> AccountLike | None:
    if account_id is None:
        return None
    acc = await get_account_by_id(db, account_id)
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
) -> AccountLike:
    return await account_service.get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=account_type,
        currency=currency,
        name=name,
        code=code,
    )


async def _list_statement_unmatched_txns(db: AsyncSession, statement: StatementSummaryView, user_id: UUID) -> list[Any]:
    user_txn_ids = await list_user_atomic_transaction_ids(db, user_id)
    matched_ids = (
        set(
            (
                await db.execute(
                    select(ReconciliationMatch.atomic_txn_id).where(
                        ReconciliationMatch.atomic_txn_id.in_(user_txn_ids),
                        ReconciliationMatch.status.notin_(
                            (ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)
                        ),
                        ReconciliationMatch.superseded_by_id.is_(None),
                        ReconciliationMatch.atomic_txn_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if user_txn_ids
        else set()
    )
    return await list_effective_atomic_transactions(
        db,
        user_id,
        statement_id=statement.id,
        exclude_ids=matched_ids,
        exclude_subqueries=(posted_statement_source_ids(user_id),),
        order_by="id",
    )


def _suggestion_rationale(suggestion: ClassificationSuggestion) -> str:
    if suggestion.corrected:
        return f"Category corrected by the user: {suggestion.category}"
    return f"Accepted AI suggestion {suggestion.category} (score {suggestion.confidence})"


async def _balance_sheet_disposition_for(
    db: AsyncSession, user_id: UUID, txn: AtomicTransactionView, suggestion: ClassificationSuggestion
) -> tuple[EconomicIntent, AccountLike, str, str] | None:
    booking = balance_sheet_booking(suggestion.category, txn.direction, txn.currency)
    if booking is None:
        return None
    intent, account_type, name = booking
    if suggestion.booking == "investment_trade" and await has_matching_posted_investment_trade(
        db,
        user_id,
        txn_date=txn.txn_date,
        currency=txn.currency,
        direction=txn.direction,
        amount=txn.amount,
    ):
        return None
    account = await _active_user_account(
        db, suggestion.account_id, user_id, txn.currency, account_type
    ) or await _get_or_create_default_counter_account(db, user_id, account_type, txn.currency, name=name)
    return intent, account, suggestion.category, _suggestion_rationale(suggestion)


async def _accepted_suggestion_for(
    db: AsyncSession, user_id: UUID, txn: AtomicTransactionView, suggestion: ClassificationSuggestion | None
) -> tuple[EconomicIntent, AccountLike, str, str] | None:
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


async def post_and_settle_named_transfers(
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


async def post_named_transfers_for_user(
    db: AsyncSession, user_id: UUID, transactions: Sequence[AtomicTransactionView]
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
    return await post_and_settle_named_transfers(db, user_id, named, suggestions, default_accepted_by="system")


async def auto_fill_default_statement_dispositions(
    db: AsyncSession, statement: StatementSummaryView, user_id: UUID
) -> int:
    """Accept draft AI suggestions and fill general counter accounts for the rest without calling an LLM."""
    if await lock_statement_for_run(db, statement.id, user_id, allowed=frozenset(BankStatementStatus)) is None:
        return 0
    active_run = await get_active_run(db, statement.id)
    if active_run is not None:
        raise ActiveRunExists(active_run.id)
    unmatched_txns = await _list_statement_unmatched_txns(db, statement, user_id)
    if not unmatched_txns:
        return 0

    dependencies = _compose_reviewed_disposition_dependencies(db)
    resolved_count = 0
    accounts_cache: dict[tuple[AccountType, str], AccountLike] = {}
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

    resolved_count += await post_and_settle_named_transfers(
        db, user_id, named_transfers, suggestions, base_currency=base_currency
    )
    return resolved_count


__all__ = [
    "auto_fill_default_statement_dispositions",
    "post_and_settle_named_transfers",
    "post_named_transfers_for_user",
]
