"""Reconciliation Stage-2 review queue and consistency check endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from src.composition import settle_transfers
from src.deps import Ctx, ReadCtx
from src.reconciliation import (
    CheckStatus,
    CheckType,
    derive_reconciliation_score_tier,
    get_active_reconciliation_statement,
    get_stage2_queue,
    list_checks,
    load_transactions_by_ids,
    parse_check_resolution_action,
    resolve_check,
    run_all_consistency_checks,
)
from src.schemas.reconciliation import (
    ConsistencyCheckListResponse,
    ConsistencyCheckResponse,
    ConsistencyCheckRunRequest,
    ResolveCheckRequest,
    Stage2PendingMatch,
    Stage2ReviewQueueResponse,
)

router = APIRouter()


@router.get("/review-queue", response_model=Stage2ReviewQueueResponse)
async def get_stage2_review_queue(ctx: ReadCtx, run_id: str | None = None) -> Stage2ReviewQueueResponse:
    """Return the Stage-2 review queue (pending matches + consistency checks)."""
    db, user_id = ctx.db, ctx.user_id
    matches = await get_stage2_queue(db, user_id, run_id=run_id)
    txn_ids = {m.atomic_txn_id for m in matches}
    txn_map = await load_transactions_by_ids(db, txn_ids)
    pending_matches = [
        Stage2PendingMatch(
            id=m.id,
            match_score=m.match_score,
            status=m.status.value,
            created_at=m.created_at,
            description=txn.description if (txn := txn_map.get(m.atomic_txn_id)) else None,
            amount=txn.amount if txn else None,
            txn_date=txn.txn_date if txn else None,
            confidence_tier=derive_reconciliation_score_tier(m.match_score),
        )
        for m in matches
    ]
    checks, _ = await list_checks(db, user_id, status=CheckStatus.PENDING, run_id=run_id, limit=None)
    unresolved = any(c.severity is None or c.severity != "low" for c in checks)
    return Stage2ReviewQueueResponse(
        pending_matches=pending_matches,
        consistency_checks=[ConsistencyCheckResponse.model_validate(c) for c in checks],
        has_unresolved_checks=unresolved,
    )


@router.post("/consistency-checks/runs", response_model=ConsistencyCheckListResponse)
async def run_stage2_checks(request: ConsistencyCheckRunRequest, ctx: Ctx) -> ConsistencyCheckListResponse:
    """Run consistency checks for a statement."""
    db, user_id = ctx.db, ctx.user_id
    await get_active_reconciliation_statement(db, request.statement_id, user_id)
    checks = await run_all_consistency_checks(db, user_id, request.statement_id)
    await db.flush()
    return ConsistencyCheckListResponse(
        items=[ConsistencyCheckResponse.model_validate(c) for c in checks],
        total=len(checks),
    )


@router.get("/consistency-checks", response_model=ConsistencyCheckListResponse)
async def list_consistency_checks(
    ctx: ReadCtx,
    status: CheckStatus | None = None,
    check_type: CheckType | None = None,
    run_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500, description="Maximum items to return")] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ConsistencyCheckListResponse:
    """List consistency checks for the current user."""
    checks, total = await list_checks(
        ctx.db, ctx.user_id, status=status, check_type=check_type, run_id=run_id, limit=limit, offset=offset
    )
    return ConsistencyCheckListResponse(
        items=[ConsistencyCheckResponse.model_validate(c) for c in checks],
        total=total,
    )


@router.post("/consistency-checks/{check_id}/resolutions", response_model=ConsistencyCheckResponse)
async def resolve_consistency_check(check_id: UUID, request: ResolveCheckRequest, ctx: Ctx) -> ConsistencyCheckResponse:
    """Resolve a consistency check."""
    db, user_id = ctx.db, ctx.user_id
    check = await resolve_check(db, check_id, parse_check_resolution_action(request.action), user_id, request.note)
    await settle_transfers(db, user_id)
    await db.flush()
    return ConsistencyCheckResponse.model_validate(check)
