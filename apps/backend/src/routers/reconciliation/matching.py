"""Reconciliation matching endpoints."""

from uuid import UUID

from fastapi import APIRouter, Query, status

import src.routers.reconciliation as _pkg
from src.composition import settle_transfers
from src.deps import Ctx, ReadCtx
from src.observability import ensure_request_id, log_financial_mutation, safe_error_message
from src.reconciliation import (
    ReconciliationStatus,
    accept_match as accept_match_service,
    batch_decide_matches,
    count_pending_review_items,
    count_unmatched_transactions,
    get_active_reconciliation_statement,
    get_pending_items,
    get_reconciliation_stats,
    list_reconciliation_matches_page,
    reject_match as reject_match_service,
)
from src.schemas.reconciliation import (
    ReconciliationMatchBatchRequest,
    ReconciliationMatchBatchResponse,
    ReconciliationMatchDecisionRequest,
    ReconciliationMatchListResponse,
    ReconciliationMatchResponse,
    ReconciliationRunRequest,
    ReconciliationRunResponse,
    ReconciliationStatsResponse,
)

router = APIRouter()


@router.post("/runs", response_model=ReconciliationRunResponse, status_code=status.HTTP_200_OK)
async def run_reconciliation(
    payload: ReconciliationRunRequest,
    *,
    ctx: Ctx,
) -> ReconciliationRunResponse:
    """Run the reconciliation pipeline for the current user."""
    db, user_id = ctx.db, ctx.user_id
    statement = (
        await get_active_reconciliation_statement(db, payload.statement_id, user_id) if payload.statement_id else None
    )

    request_id = ensure_request_id()
    statement_id = str(payload.statement_id) if payload.statement_id else None
    _pkg.logger.info(
        "reconciliation.run.started",
        audit_event="reconciliation.run.started",
        request_id=request_id,
        statement_id=statement_id,
        phase="matching_started",
        progress=None,
        limit=payload.limit,
    )
    try:
        currency = await ctx.get_base_currency()
        # End the read-only pre-flight transaction so execute_matching can release the pooled DB connection across LLM I/O.
        await db.rollback()
        matches = await _pkg.execute_matching(
            db,
            limit=payload.limit,
            user_id=user_id,
            currency=currency,
            release_session_for_llm=True,
        )
        await settle_transfers(db, user_id, base_currency=currency)
    except Exception as exc:
        _pkg.logger.exception(
            "reconciliation.run.failed",
            audit_event="reconciliation.run.failed",
            request_id=request_id,
            statement_id=statement_id,
            phase="matching_failed",
            progress=None,
            limit=payload.limit,
            error_type=type(exc).__name__,
            safe_error_message=safe_error_message(str(exc)),
        )
        raise

    auto_accepted = sum(1 for m in matches if m.status.value == "auto_accepted")
    pending_review = sum(1 for m in matches if m.status.value == "pending_review")

    if payload.statement_id:
        statement = await get_active_reconciliation_statement(db, payload.statement_id, user_id)
    unmatched_count = await count_unmatched_transactions(db, user_id=user_id, statement=statement)

    _pkg.logger.info(
        "reconciliation.run.completed",
        audit_event="reconciliation.run.completed",
        request_id=request_id,
        statement_id=statement_id,
        phase="matching_completed",
        progress=None,
        limit=payload.limit,
        matches_created=len(matches),
        auto_accepted=auto_accepted,
        pending_review=pending_review,
        unmatched=unmatched_count,
    )
    return ReconciliationRunResponse(
        matches_created=len(matches),
        auto_accepted=auto_accepted,
        pending_review=pending_review,
        unmatched=unmatched_count,
    )


@router.get("/matches", response_model=ReconciliationMatchListResponse)
async def list_matches(
    status_filter: ReconciliationStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    *,
    ctx: ReadCtx,
) -> ReconciliationMatchListResponse:
    """Return reconciliation matches for the current user."""
    db, user_id = ctx.db, ctx.user_id
    matches, total = await list_reconciliation_matches_page(
        db,
        user_id=user_id,
        status=ReconciliationStatus(status_filter.value) if status_filter else None,
        limit=limit,
        offset=offset,
    )
    return ReconciliationMatchListResponse(items=await _pkg._load_match_responses(db, matches, user_id), total=total)


@router.get("/pending", response_model=ReconciliationMatchListResponse)
async def pending_review_queue(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    *,
    ctx: ReadCtx,
) -> ReconciliationMatchListResponse:
    """Return the Stage-2 pending review queue."""
    db, user_id = ctx.db, ctx.user_id
    matches = await get_pending_items(db, limit=limit, offset=offset, user_id=user_id)
    total = await count_pending_review_items(db, user_id=user_id)
    return ReconciliationMatchListResponse(items=await _pkg._load_match_responses(db, matches, user_id), total=total)


@router.patch("/matches/{match_id}", response_model=ReconciliationMatchResponse)
async def update_match_decision(
    match_id: UUID,
    payload: ReconciliationMatchDecisionRequest,
    *,
    ctx: Ctx,
) -> ReconciliationMatchResponse:
    """Accept or reject one reconciliation match."""
    db, user_id = ctx.db, ctx.user_id
    if payload.action == "accept":
        match = await accept_match_service(db, match_id, user_id=user_id)
    else:
        match = await reject_match_service(db, match_id, user_id=user_id)
    await db.flush()
    if payload.action == "accept":
        # The entry is the money of this row too now, which can change what stands for a row of several statements.
        await settle_transfers(db, user_id)
        log_financial_mutation(
            _pkg.logger,
            "reconciliation.match.accepted",
            user_id=user_id,
            action="accept",
            resource_type="reconciliation_match",
            resource_id=match.id,
            status=match.status.value,
        )
    return (await _pkg._load_match_responses(db, [match], user_id))[0]


@router.post("/matches", response_model=ReconciliationMatchBatchResponse)
async def batch_update_matches(
    payload: ReconciliationMatchBatchRequest, *, ctx: Ctx
) -> ReconciliationMatchBatchResponse:
    """Apply a batch accept or reject decision to pending reconciliation matches."""
    db, user_id = ctx.db, ctx.user_id
    result = await batch_decide_matches(
        db,
        user_id=user_id,
        action=payload.action,
        match_ids=payload.match_ids,
        run_id=payload.run_id,
        min_score=payload.min_score,
    )

    if payload.match_ids:
        await db.flush()
        if payload.action == "accept":
            await settle_transfers(db, user_id)
            log_financial_mutation(
                _pkg.logger,
                "reconciliation.match.batch_accepted",
                user_id=user_id,
                action="batch_accept",
                resource_type="reconciliation_match",
                resource_id="batch",
                requested_count=len(payload.match_ids),
                accepted_count=result.approved_count,
            )
        else:
            log_financial_mutation(
                _pkg.logger,
                "reconciliation.match.batch_rejected",
                user_id=user_id,
                action="batch_reject",
                resource_type="reconciliation_match",
                resource_id="batch",
                requested_count=len(payload.match_ids),
                rejected_count=result.rejected_count,
            )
    return ReconciliationMatchBatchResponse(
        approved_count=result.approved_count,
        rejected_count=result.rejected_count,
        journal_entries_reconciled=result.journal_entries_reconciled,
    )


@router.get("/stats", response_model=ReconciliationStatsResponse)
async def reconciliation_stats(*, ctx: ReadCtx) -> ReconciliationStatsResponse:
    """Return reconciliation statistics."""
    stats = await get_reconciliation_stats(ctx.db, ctx.user_id, include_distribution=True)
    return ReconciliationStatsResponse(
        total_transactions=stats.total_transactions,
        matched_transactions=stats.matched_transactions,
        unmatched_transactions=stats.unmatched_transactions,
        pending_review=stats.pending_review,
        auto_accepted=stats.auto_accepted,
        match_rate=stats.match_rate,
        score_distribution=stats.score_distribution or {},
    )
