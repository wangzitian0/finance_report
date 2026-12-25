"""Classification suggestions, feedback, and correction loop routes."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

import src.routers.statements as _pkg
from src.deps import Ctx, ReadCtx
from src.platform import ResourceNotFoundError
from src.schemas.extraction import (
    AiFeedbackRequest,
    AiFeedbackResponse,
    AiSuggestionListResponse,
    AiSuggestionResponse,
    CorrectionLoopReplayResponse,
    CorrectionRequest,
    CorrectionResponse,
)

router = APIRouter()


@router.get("/classification-suggestions", response_model=AiSuggestionListResponse)
async def list_classification_suggestions(
    ctx: ReadCtx,
    limit: Annotated[int, Query(ge=1, le=200, description="Maximum items to return")] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    statement_id: Annotated[UUID | None, Query(description="Optional statement ID filter")] = None,
) -> AiSuggestionListResponse:
    """List pending AI classification suggestions in the 60-84 review band."""
    rows, total = await _pkg.list_pending_classification_suggestions_page(
        ctx.db,
        ctx.user_id,
        statement_id=statement_id,
        limit=limit,
        offset=offset,
    )
    items: list[AiSuggestionResponse] = []
    for cls, txn in rows:
        raw_cat = cls.tags.get("category") if isinstance(cls.tags, dict) else None
        suggested = (
            raw_cat
            if isinstance(raw_cat, str) and raw_cat
            else (str(cls.account_id) if cls.account_id else "AI classification")
        )
        items.append(
            AiSuggestionResponse(
                suggestion_id=cls.id,
                transaction=txn.description,
                suggested_category_or_match=suggested,
                ai_score=cls.confidence_score or 60,
                ai_reasoning="Pending AI classification suggestion requires human review.",
                direction=_pkg._txn_direction(txn),
            )
        )
    return AiSuggestionListResponse(items=items, total=total)


@router.post("/classification-feedback", response_model=AiFeedbackResponse, status_code=status.HTTP_201_CREATED)
async def create_classification_feedback(
    payload: AiFeedbackRequest,
    ctx: Ctx,
) -> AiFeedbackResponse:
    """Persist user feedback for a classification suggestion and apply it to the draft."""
    db, user_id = ctx.db, ctx.user_id
    recorded = await _pkg.record_classification_feedback(
        db,
        user_id=user_id,
        suggestion_id=payload.suggestion_id,
        action=payload.action,
        corrected_value=payload.corrected_value,
    )
    if recorded is None:
        raise ResourceNotFoundError("Classification suggestion not found")
    feedback, effect = recorded
    await db.flush()
    await db.refresh(feedback)
    response = AiFeedbackResponse.model_validate(feedback)
    response.effect = effect
    return response


@router.post("/corrections", response_model=CorrectionResponse, status_code=status.HTTP_201_CREATED)
async def create_correction(
    body: CorrectionRequest,
    *,
    ctx: Ctx,
) -> CorrectionResponse:
    """Record a user correction to an AI-suggested category."""
    db, user_id = ctx.db, ctx.user_id
    correction = await _pkg.record_correction(
        db,
        user_id=user_id,
        transaction_id=body.transaction_id,
        corrected_category=body.corrected_category,
        corrected_account_id=body.corrected_account_id,
        **_pkg.compose_correction_callbacks(),
    )
    await db.flush()
    await _pkg.keep_correction(db, user_id, correction.transaction_id, correction.corrected_category)
    return CorrectionResponse(
        id=correction.id,
        transaction_id=correction.transaction_id,
        original_category=correction.original_category,
        corrected_category=correction.corrected_category,
    )


@router.get("/correction-loop/replay", response_model=CorrectionLoopReplayResponse)
async def get_correction_loop_replay(ctx: ReadCtx) -> CorrectionLoopReplayResponse:
    """Surface the held-out replay of the live correction corpus."""
    result = await _pkg._CORRECTION_LOOP.replay(ctx.db, ctx.user_id)
    return CorrectionLoopReplayResponse(
        holdout_size=result.holdout_size,
        grounded=result.grounded,
        proportion_before=result.proportion_before,
        proportion_after=result.proportion_after,
        reduced=result.reduced,
        high_confidence_count=result.high_confidence_count,
        medium_confidence_count=result.medium_confidence_count,
        low_confidence_count=result.low_confidence_count,
        low_confidence_proportion=result.low_confidence_proportion,
    )
