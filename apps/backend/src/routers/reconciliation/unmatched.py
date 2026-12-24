"""Reconciliation unmatched transactions, adjustments, and processing-transfer endpoints."""

from uuid import UUID

from fastapi import APIRouter, Query, status

import src.routers.reconciliation as _pkg
from src.composition import compose_reviewed_disposition_dependencies
from src.deps import Ctx, Pagination, ReadCtx
from src.observability import log_financial_mutation
from src.reconciliation import (
    ReviewedDispositionCommand,
    ReviewedDispositionLeg,
    ReviewedSplitCommand,
    apply_reconciliation_adjustment,
    build_entry_summary,
    detect_anomalies,
    get_owned_adjustment_account,
    get_owned_reconciliation_transaction,
    get_processing_transfer_summary,
    list_pending_processing_transfers_page,
    list_unmatched_transactions_page,
    load_journal_entry_summary_by_id,
    settle_transfers_of_book,
    submit_reviewed_disposition,
)
from src.schemas.reconciliation import (
    AnomalyResponse,
    BankTransactionSummary,
    JournalEntrySummary,
    ProcessingPendingItem,
    ProcessingPendingListResponse,
    ProcessingSummaryResponse,
    ReconciliationAdjustmentRequest,
    ReconciliationAdjustmentResponse,
    ReviewedDispositionRequest,
    UnmatchedTransactionsResponse,
)

router = APIRouter()


@router.get("/unmatched", response_model=UnmatchedTransactionsResponse)
async def list_unmatched(
    statement_id: UUID | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    *,
    ctx: ReadCtx,
) -> UnmatchedTransactionsResponse:
    """Return unmatched transactions."""
    rows, total = await list_unmatched_transactions_page(
        ctx.db,
        user_id=ctx.user_id,
        statement_id=statement_id,
        limit=limit,
        offset=offset,
    )
    return UnmatchedTransactionsResponse(items=[BankTransactionSummary.model_validate(r) for r in rows], total=total)


@router.post("/unmatched/{txn_id}/reviewed-dispositions", response_model=JournalEntrySummary)
async def submit_unmatched_reviewed_disposition(
    txn_id: UUID,
    payload: ReviewedDispositionRequest,
    *,
    ctx: Ctx,
) -> JournalEntrySummary:
    """Post one unmatched source transaction from explicit reviewed economic meaning."""
    db, user_id = ctx.db, ctx.user_id
    command: ReviewedDispositionCommand | ReviewedSplitCommand
    if payload.legs is not None:
        command = ReviewedSplitCommand(
            legs=tuple(
                ReviewedDispositionLeg(
                    account_id=leg.account_id, intent=leg.intent, amount=leg.amount, category=leg.category
                )
                for leg in payload.legs
            ),
            rationale=payload.rationale,
        )
    else:
        assert payload.intent is not None and payload.counter_account_id is not None  # the request model
        command = ReviewedDispositionCommand(
            intent=payload.intent,
            counter_account_id=payload.counter_account_id,
            category=payload.category,
            rationale=payload.rationale,
        )
    base_currency = await ctx.get_base_currency()
    entry = await submit_reviewed_disposition(
        db,
        transaction_id=txn_id,
        user_id=user_id,
        command=command,
        dependencies=compose_reviewed_disposition_dependencies(db),
        base_currency=base_currency,
    )
    await settle_transfers_of_book(db, user_id, base_currency=base_currency)
    response = JournalEntrySummary.model_validate(
        await load_journal_entry_summary_by_id(db, entry.id), from_attributes=True
    )
    await db.flush()
    return response


@router.get("/transactions/{txn_id}/anomalies", response_model=list[AnomalyResponse])
async def list_anomalies(txn_id: UUID, *, ctx: ReadCtx, pagination: Pagination) -> list[AnomalyResponse]:
    """Return reconciliation anomalies."""
    db, user_id = ctx.db, ctx.user_id
    txn = await get_owned_reconciliation_transaction(db, txn_id, user_id)
    anomalies = await detect_anomalies(db, txn, user_id=user_id, limit=pagination.limit, offset=pagination.offset)
    return [AnomalyResponse(**a.__dict__) for a in anomalies]


@router.post("/adjustments", response_model=ReconciliationAdjustmentResponse, status_code=status.HTTP_200_OK)
async def post_reconciliation_adjustment(
    payload: ReconciliationAdjustmentRequest, *, ctx: Ctx
) -> ReconciliationAdjustmentResponse:
    """Post an immaterial penny rounding adjustment."""
    db, user_id = ctx.db, ctx.user_id
    account = await get_owned_adjustment_account(db, payload.account_id, user_id)
    base_currency = await ctx.get_base_currency()
    result = await apply_reconciliation_adjustment(
        db,
        account=account,
        base_currency=base_currency,
        bank_balance=payload.bank_balance,
        book_balance=payload.book_balance,
        threshold=payload.threshold,
        fx_rate=payload.fx_rate,
        entry_date=payload.entry_date,
    )
    if result.entry is not None:
        await db.refresh(result.entry, ["lines"])
    await db.flush()

    if result.entry is not None:
        log_financial_mutation(
            _pkg.logger,
            "reconciliation.adjustment.posted",
            user_id=user_id,
            action="adjustment",
            resource_type="journal_entry",
            resource_id=result.entry.id,
            difference=str(result.difference),
        )
    return ReconciliationAdjustmentResponse(
        account_id=result.account_id,
        bank_balance=result.bank_balance,
        book_balance=result.book_balance,
        difference=result.difference,
        is_gain=result.is_gain,
        journal_entry_id=result.journal_entry_id,
        entry=(
            JournalEntrySummary.model_validate(build_entry_summary(result.entry), from_attributes=True)
            if result.entry is not None
            else None
        ),
    )


@router.get("/transfers/summary", response_model=ProcessingSummaryResponse)
async def get_processing_summary(
    ctx: ReadCtx,
) -> ProcessingSummaryResponse:
    """Return the processing-account in-transit transfer summary."""
    default_currency = await ctx.get_base_currency()
    summary = await get_processing_transfer_summary(ctx.db, ctx.user_id, default_currency=default_currency)
    return ProcessingSummaryResponse(
        pending_count=summary.pending_count,
        pending_total=summary.pending_total,
        current_balance=summary.current_balance,
        currency=summary.currency,
        oldest_pending_date=summary.oldest_pending_date,
    )


@router.get("/transfers/pending", response_model=ProcessingPendingListResponse)
async def list_processing_pending(
    *,
    ctx: ReadCtx,
    pagination: Pagination,
) -> ProcessingPendingListResponse:
    """Return pending unpaired transfer legs in the processing pipeline."""
    default_currency = await ctx.get_base_currency()
    legs, total = await list_pending_processing_transfers_page(
        ctx.db,
        ctx.user_id,
        default_currency=default_currency,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    items = [ProcessingPendingItem(**leg) for leg in legs]
    return ProcessingPendingListResponse(items=items, total=total)
