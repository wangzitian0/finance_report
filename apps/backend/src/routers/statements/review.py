"""Stage 1 statement review, approval, rejection, and conflict resolution routes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body

import src.routers.statements as _pkg
from src.deps import Ctx, ReadCtx
from src.extraction import AtomicTransactionView, ReviewedStatementEnvelopeCommand, RunHints, StatementSummaryView
from src.platform import PreconditionFailedError, ServiceUnavailableError
from src.runtime import StorageError
from src.schemas import BankStatementResponse, StatementDecisionRequest
from src.schemas.extraction import (
    BalanceValidationResult,
    CaliberCheckpointBreakResponse,
    CaliberObservationResponse,
    CaliberReconciliationResponse,
    OtherStatementMatchResponse,
    ResolveConflictsRequest,
    ReviewConflictCandidate,
    ReviewedStatementEnvelopeRequest,
    ReviewedStatementEnvelopeResponse,
    ReviewConflictsResolveResponse,
    ReviewConflictsResponse,
    Stage1ApprovalRequest,
    Stage1ApprovalResponse,
    StatementReviewResponse,
    compose_statement_response,
)

router = APIRouter()


def _approval_response(statement: StatementSummaryView, created_count: int) -> Stage1ApprovalResponse:
    return Stage1ApprovalResponse(
        id=statement.id,
        account_id=statement.account_id,
        status=statement.status,
        validation_error=statement.validation_error,
        journal_entries_created=created_count,
    )


def _envelope_response(envelope, digest: str) -> ReviewedStatementEnvelopeResponse:
    return ReviewedStatementEnvelopeResponse(
        id=envelope.id,
        source_result_digest=digest,
        account_id=envelope.account_id,
        currency=envelope.currency,
        period_start=envelope.period_start,
        period_end=envelope.period_end,
        opening_balance=envelope.opening_balance,
        closing_balance=envelope.closing_balance,
        rationale=envelope.rationale,
        institution=envelope.institution,
        review_trace_record_id=envelope.review_trace_record_id,
        created_at=envelope.created_at,
    )


def _parse_iso_date_or_none(raw: object) -> date | None:
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return date.fromisoformat(raw.strip()[:10])
        except ValueError:
            return None
    return None


def _build_caliber_review_payload(
    caliber_records: Sequence[Any],
    current_metadata: Mapping[str, Any] | None = None,
) -> tuple[list[CaliberObservationResponse], CaliberReconciliationResponse | None]:
    observations: list[CaliberObservationResponse] = []
    reconciliation: CaliberReconciliationResponse | None = None
    reconcile_raw: Any = current_metadata.get("caliber_reconciliation") if isinstance(current_metadata, dict) else None
    for rec in caliber_records:
        payload = rec.payload if isinstance(rec.payload, dict) else {}
        balances = payload.get("balances") if isinstance(payload.get("balances"), list) else []
        first_bal = balances[0] if balances and isinstance(balances[0], dict) else {}
        opening = first_bal.get("opening")
        closing = first_bal.get("closing")
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        if reconcile_raw is None and isinstance(metadata.get("caliber_reconciliation"), dict):
            reconcile_raw = metadata["caliber_reconciliation"]
        txns = payload.get("transactions")
        discrepancy_reason = metadata.get("discrepancy_reason")
        observations.append(
            CaliberObservationResponse(
                caliber=rec.caliber,
                run_id=rec.run_id,
                page_numbers=[int(p) for p in (rec.page_numbers or []) if isinstance(p, int)],
                currency=payload.get("statement_currency") or first_bal.get("currency"),
                period_start=_parse_iso_date_or_none(payload.get("period_start")),
                period_end=_parse_iso_date_or_none(payload.get("period_end")),
                opening_balance=str(opening) if opening is not None else None,
                closing_balance=str(closing) if closing is not None else None,
                transaction_count=len(txns) if isinstance(txns, list) else 0,
                content_digest=rec.content_digest,
                discrepancy_reason=str(discrepancy_reason) if discrepancy_reason else None,
                created_at=rec.created_at,
            )
        )
    if isinstance(reconcile_raw, dict):
        breaks = [
            CaliberCheckpointBreakResponse(
                page_numbers=[int(p) for p in (item.get("page_numbers") or []) if isinstance(p, int)],
                reason=str(item.get("reason") or ""),
                expected_delta=str(item["expected_delta"]) if item.get("expected_delta") is not None else None,
            )
            for item in (reconcile_raw.get("checkpoint_breaks") or [])
            if isinstance(item, dict)
        ]
        reconciliation = CaliberReconciliationResponse(
            agreed=bool(reconcile_raw.get("agreed", True)),
            calibers_checked=[str(c) for c in (reconcile_raw.get("calibers_checked") or [])],
            header_closing_match=reconcile_raw.get("header_closing_match"),
            header_vs_rows_meta_match=reconcile_raw.get("header_vs_rows_meta_match"),
            chain_break_index=reconcile_raw.get("chain_break_index"),
            discrepancy_pages=[int(p) for p in (reconcile_raw.get("discrepancy_pages") or []) if isinstance(p, int)],
            review_reasons=[str(r) for r in (reconcile_raw.get("review_reasons") or [])],
            checkpoint_breaks=breaks,
        )
    return observations, reconciliation


@router.get("/{statement_id}/review", response_model=StatementReviewResponse)
async def get_statement_for_review(statement_id: UUID, ctx: ReadCtx) -> StatementReviewResponse:
    """Get Stage 1 review data for a statement."""
    db, user_id = ctx.db, ctx.user_id
    statement = await _pkg._get_statement_or_404(db, statement_id, user_id)
    uploaded_document = await _pkg._resolve_uploaded_document(db, statement, user_id)
    # Load caliber/result records before resolve_statement_transactions so the session identity map caches
    # statement.current_extraction_result_id and avoids a separate primary-key fetch per review request (#3347).
    caliber_records = await _pkg.list_statement_caliber_results(db, user_id=user_id, statement_id=statement.id)
    transactions = await _pkg.resolve_statement_transactions(db, statement)

    validation_result = await _pkg.validate_balance_chain(
        db, statement_id, statement=statement, transactions=transactions
    )
    if statement.current_extraction_result_id is not None:
        reviewed_envelope = await _pkg.current_reviewed_statement_envelope(
            db, user_id=user_id, statement_id=statement.id
        )
        source_result = await _pkg.get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement.id, statement=statement
        )
    else:
        reviewed_envelope = None
        source_result = None
    source_result_digest = source_result.content_digest if source_result is not None else None
    caliber_observations, caliber_reconciliation = _build_caliber_review_payload(
        caliber_records,
        statement.extraction_metadata if isinstance(statement.extraction_metadata, dict) else None,
    )

    suggestions = await _pkg.classification_suggestions(db, [t.id for t in transactions]) if transactions else {}
    base_response = compose_statement_response(statement, uploaded_document, transactions, suggestions=suggestions)
    source_missing_facts = list(source_result.missing_required_facts) if source_result is not None else []
    merged_issue_codes = list(base_response.issue_codes)
    if source_missing_facts:
        from src.extraction import classify_statement_issue_codes

        for code in classify_statement_issue_codes(missing_facts=source_missing_facts):
            if code not in merged_issue_codes:
                merged_issue_codes.append(code)

    promoted_authoritative = (
        await _pkg.is_source_result_promoted_authoritative(db, user_id=user_id, source_result=source_result)
        if source_result is not None
        else None
    )
    return StatementReviewResponse(
        **{**base_response.model_dump(), "issue_codes": merged_issue_codes},
        stage1_status=statement.stage1_status,
        stage1_reviewed_at=statement.stage1_reviewed_at,
        manual_opening_balance=statement.manual_opening_balance,
        source_result_digest=source_result_digest,
        source_missing_facts=source_missing_facts,
        source_envelope_reviewable=_pkg.supports_reviewed_statement_envelope(
            source_result, promoted_authoritative=promoted_authoritative
        )
        if source_result is not None
        else False,
        reviewed_envelope=_envelope_response(reviewed_envelope, source_result_digest or "")
        if reviewed_envelope is not None
        else None,
        balance_validation_result=BalanceValidationResult.model_validate(validation_result),
        caliber_observations=caliber_observations,
        caliber_reconciliation=caliber_reconciliation,
    )


@router.post("/{statement_id}/review-envelopes", response_model=ReviewedStatementEnvelopeResponse)
async def confirm_statement_review_envelope(
    statement_id: UUID,
    request: ReviewedStatementEnvelopeRequest,
    ctx: Ctx,
) -> ReviewedStatementEnvelopeResponse:
    """Append a typed human confirmation over the statement's current source result."""
    db, user_id = ctx.db, ctx.user_id
    envelope = await _pkg.confirm_reviewed_statement_envelope(
        db,
        user_id=user_id,
        statement_id=statement_id,
        command=ReviewedStatementEnvelopeCommand(**request.model_dump()),
        trace_emitter=_pkg.compose_statement_posting_dependencies().trace_emitter_factory(db),
    )
    await db.flush()
    return _envelope_response(envelope, request.source_result_digest)


@router.post("/{statement_id}/approvals", response_model=Stage1ApprovalResponse)
async def approve_statement_stage1(
    statement_id: UUID,
    ctx: Ctx,
    request: Annotated[Stage1ApprovalRequest | None, Body()] = None,
) -> Stage1ApprovalResponse:
    """Stage 1: Approve statement with balance validation."""
    db, user_id = ctx.db, ctx.user_id
    await _pkg.acquire_user_statement_approval_lock(db, user_id)
    statement = await _pkg._get_statement_or_404(db, statement_id, user_id)
    # The approve posts the current extraction result. The request names the result that the reviewer saw, so a
    # result that a rerun wrote after the page loaded gives 409 below and is not posted unseen (#3025).
    if statement.current_extraction_result_id is not None and not (request and request.expected_source_result_digest):
        raise PreconditionFailedError(
            "Approve must name the extraction result that you reviewed. Send expected_source_result_digest."
        )
    # A held approval changes nothing: no account is created or linked and no row is filled in or posted.
    if statement.status == _pkg.BankStatementStatus.PARSED:
        transactions = await _pkg.resolve_statement_transactions(db, statement)
        held = await _pkg.hold_for_match_decision(db, statement, user_id, transactions)
        if held is not None:
            await db.commit()
            _pkg._posting_count_or_conflict(held)
    preloaded_account: Any | None = None
    if request and request.account_id is not None:
        await _pkg.assign_statement_account(db, statement, request.account_id)
        preloaded_account = await _pkg.resolve_statement_posting_account(db, statement, user_id)
    elif request and request.create_account_if_missing and not statement.account_id:
        preloaded_account = await _pkg.create_statement_account_from_confirmation(db, statement, user_id)
    elif not statement.account_id:
        preloaded_account = await _pkg.resolve_statement_posting_account(db, statement, user_id)
    auto_filled = (
        await _pkg.auto_fill_default_statement_dispositions(db, statement, user_id)
        if request and request.auto_fill_default_categories
        else 0
    )
    outcome = await _pkg.approve_statement_workflow(
        db,
        statement_id,
        user_id,
        dependencies=_pkg.compose_statement_posting_dependencies(),
        preloaded_bank_account=preloaded_account,
        base_currency=await ctx.get_base_currency(),
        expected_source_result_digest=request.expected_source_result_digest if request else None,
    )

    created_count = _pkg._posting_count_or_conflict(outcome) + auto_filled
    return _approval_response(statement, created_count)


@router.post("/{statement_id}/rejections", response_model=BankStatementResponse)
async def reject_statement_stage1(
    statement_id: UUID,
    decision: StatementDecisionRequest,
    ctx: Ctx,
) -> BankStatementResponse:
    """Stage 1: Reject statement and enqueue reparse. The notes become the hint note of the rerun."""
    db, user_id = ctx.db, ctx.user_id
    statement = await _pkg._get_statement_or_404(db, statement_id, user_id)
    base_currency = await ctx.get_base_currency()
    try:
        return await _pkg._queue_statement_reparse(
            db,
            statement,
            user_id,
            hints=RunHints(note=decision.notes or None),
            allowed_statuses=_pkg._REJECT_STATUSES,
            while_pending=lambda: _pkg.reject_statement_workflow(
                db,
                statement_id,
                user_id,
                reason=decision.notes,
                dependencies=_pkg.compose_statement_posting_dependencies(),
                base_currency=base_currency,
            ),
            build_response=lambda _rid: _pkg._compose_statement_response_by_id(db, statement_id, user_id),
        )
    except StorageError as exc:
        raise ServiceUnavailableError(f"Failed to fetch file from storage: {exc}") from exc


@router.get("/{statement_id}/conflicts", response_model=ReviewConflictsResponse)
async def get_review_conflicts(statement_id: UUID, ctx: ReadCtx) -> ReviewConflictsResponse:
    """Return duplicate and transfer-pair candidates for a statement."""
    db, user_id = ctx.db, ctx.user_id
    statement = await _pkg._get_statement_or_404(db, statement_id, user_id)
    transactions = await _pkg.resolve_statement_transactions(db, statement)

    def _candidate(txn: AtomicTransactionView) -> ReviewConflictCandidate:
        return ReviewConflictCandidate(
            id=txn.id,
            txn_date=txn.txn_date,
            description=txn.description,
            amount=txn.amount,
            direction=txn.direction.value if hasattr(txn.direction, "value") else str(txn.direction),
        )

    duplicates, transfer_pairs = _pkg.find_statement_review_conflicts(transactions)
    other_matches = await _pkg.find_other_account_statement_matches(db, statement, transactions)
    current_result = (
        await _pkg.get_current_statement_extraction_result(
            db, user_id=user_id, statement_id=statement_id, statement=statement
        )
        if statement.current_extraction_result_id is not None
        else None
    )
    current_digest = current_result.content_digest if current_result is not None else None
    return ReviewConflictsResponse(
        duplicates=[_candidate(txn) for txn in duplicates],
        transfer_pairs=[_candidate(txn) for txn in transfer_pairs],
        other_statement_matches=[
            OtherStatementMatchResponse(
                statement_id=match.statement_id,
                account_name=match.account_name,
                matched_rows=match.matched_rows,
                total_rows=match.total_rows,
            )
            for match in other_matches
        ],
        resolved=_pkg.conflict_resolution_is_current(statement, current_digest)
        and not _pkg.other_account_matches_not_confirmed(statement, other_matches),
    )


@router.post("/{statement_id}/conflict-resolutions", response_model=ReviewConflictsResolveResponse)
async def resolve_review_conflicts(
    statement_id: UUID,
    ctx: Ctx,
    request: Annotated[ResolveConflictsRequest | None, Body()] = None,
) -> ReviewConflictsResolveResponse:
    """Record that the reviewer saw the Stage-1 candidates and confirms different transactions (#962, #2958)."""
    db, user_id = ctx.db, ctx.user_id
    statement = await _pkg.resolve_statement_conflicts(
        db,
        statement_id,
        user_id,
        expected_source_result_digest=request.expected_source_result_digest if request else None,
    )
    resolved_at = statement.stage1_conflicts_resolved_at
    await db.flush()

    _pkg.logger.info(
        "stage1.conflicts.resolved",
        audit_event="stage1.conflicts.resolved",
        statement_id=str(statement_id),
        note=request.note if request else None,
    )
    return ReviewConflictsResolveResponse(resolved=True, resolved_at=resolved_at)
