"""Explicit, auditable posting command for an unmatched statement transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType, TraceEmitter, canonical_json_digest
from src.extraction import (
    AtomicTransactionView,
    DispositionContext,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    IntentProposal,
    IntentProposalOrigin,
    StatementSummaryView,
    StatementTransaction,
    assign_statement_account,
    build_disposition_trace_records,
    create_entry_from_txn,
    custody_account_type_for_statement,
    emit_disposition_trace_records,
    find_statement_by_uploaded_doc_ids,
    get_or_create_custody_account,
    list_atomic_txn_source_document_ids,
    lock_effective_atomic_transaction,
    lock_effective_transaction_statements,
)
from src.platform import ResourceNotFoundError
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    JournalEntryLike,
    get_owned_account_or_none,
    lock_anchored_non_void_entry_for_transaction,
    lock_legacy_unproven_source_entry,
)
from src.reconciliation.base import ReviewedDispositionCommand, ReviewedDispositionError
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus


@dataclass(frozen=True, slots=True)
class ReviewedDispositionDependencies:
    """Explicit policy and assurance dependencies supplied by composition."""

    trace_emitter: TraceEmitter
    disposition_policy: DispositionPolicy


def _command_digest(command: ReviewedDispositionCommand) -> str:
    payload = {
        "schema_version": "1",
        "intent": command.intent.value,
        "counter_account_id": str(command.counter_account_id),
        "category": command.category.strip() if command.category else None,
        "rationale": command.rationale.strip(),
    }
    return canonical_json_digest(payload)


def _statement_transaction(txn: AtomicTransactionView) -> StatementTransaction:
    return StatementTransaction(
        transaction_id=txn.id,
        transaction_date=txn.txn_date,
        amount=txn.amount,
        currency=txn.currency,
        direction=txn.direction,
        description=txn.description,
    )


async def ensure_statement_cash_account(
    db: AsyncSession,
    *,
    statement: StatementSummaryView,
    fallback_currency: str,
    user_id: UUID,
) -> AccountLike:
    """Return the cash account of a statement. Map one when it has none or names a securities account."""
    institution = (statement.institution or "").strip() or "Statement Account"
    if statement.account_id is not None:
        existing = await get_owned_account_or_none(
            db, user_id=user_id, account_id=statement.account_id, for_key_share=True
        )
        if existing is not None:
            if (existing.code or "").strip().upper() not in NON_CASH_ASSET_CODES:
                return existing
            # A brokerage statement that is mapped to its securities account. Its cash goes to a cash account.
            if not statement.account_last4:
                institution = f"{institution} Cash"
    custody_account_type = custody_account_type_for_statement(
        institution=statement.institution,
        opening_balance=statement.opening_balance,
        closing_balance=statement.closing_balance,
    )
    bank_account = await get_or_create_custody_account(
        db,
        user_id=user_id,
        institution=institution,
        account_last4=statement.account_last4,
        currency=(statement.currency or fallback_currency or "SGD").strip().upper(),
        account_type=custody_account_type,
        description=f"Created from reviewed disposition on statement {statement.id}",
    )
    await assign_statement_account(db, statement, bank_account.id)
    return bank_account


async def _ensure_statement_custody_account(
    db: AsyncSession,
    *,
    txn: AtomicTransactionView,
    user_id: UUID,
) -> None:
    doc_ids = await list_atomic_txn_source_document_ids(db, txn)
    statement = await find_statement_by_uploaded_doc_ids(db, user_id, doc_ids)
    if statement is None:
        return
    await ensure_statement_cash_account(db, statement=statement, fallback_currency=txn.currency, user_id=user_id)


async def _find_existing_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntryLike | None:
    # A source id by itself is historical metadata, not a proof that the
    # reviewed financial command was accepted. Only the generic anchored
    # writer can establish this command target.
    return await lock_anchored_non_void_entry_for_transaction(
        db,
        user_id=user_id,
        transaction_id=transaction_id,
    )


async def _find_legacy_source_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntryLike | None:
    """Find historical source metadata that must be corrected before re-posting."""
    return await lock_legacy_unproven_source_entry(
        db,
        user_id=user_id,
        transaction_id=transaction_id,
        source_types=STATEMENT_SOURCE_TYPES,
    )


async def _lock_txn_statements(db: AsyncSession, *, user_id: UUID, transaction_id: UUID) -> None:
    """Acquire StatementSummary locks before AtomicTransaction to keep global lock order (#3055)."""
    await lock_effective_transaction_statements(db, user_id, transaction_id)


async def submit_reviewed_disposition(
    db: AsyncSession,
    *,
    transaction_id: UUID,
    user_id: UUID,
    command: ReviewedDispositionCommand,
    dependencies: ReviewedDispositionDependencies,
    base_currency: str | None = None,
) -> JournalEntryLike:
    """Append one reviewed causal decision and post its single source entry.

    Follows the global lock order: StatementSummary -> AtomicTransaction ->
    ReconciliationMatch -> Account (FOR KEY SHARE on Account so concurrent
    postings to one shared counter account never deadlock, #3055).
    """
    await lock_effective_transaction_statements(db, user_id, transaction_id)
    txn = await lock_effective_atomic_transaction(db, user_id, transaction_id)
    if txn is None:
        raise ResourceNotFoundError("Transaction not found")

    # Rejected history remains evidence, but cannot block an explicit new human
    # decision. Only a current non-rejected match owns the active review workflow.
    matched_result = await db.execute(
        select(ReconciliationMatch.id)
        .where(
            ReconciliationMatch.atomic_txn_id == txn.id,
            ReconciliationMatch.status.notin_((ReconciliationStatus.REJECTED, ReconciliationStatus.SUPERSEDED)),
            ReconciliationMatch.superseded_by_id.is_(None),
        )
        .limit(1)
        .with_for_update()
    )
    if matched_result.scalar_one_or_none() is not None:
        raise ReviewedDispositionError("Transaction already has a reconciliation match")

    counter_account = await get_owned_account_or_none(
        db,
        user_id=user_id,
        account_id=command.counter_account_id,
        for_key_share=True,
    )
    if counter_account is None:
        raise ReviewedDispositionError("Counter account not found")
    if not counter_account.is_active:
        raise ReviewedDispositionError("Counter account must be active")
    if counter_account.currency != txn.currency:
        raise ReviewedDispositionError("Counter account currency must match the transaction currency")

    command_digest = _command_digest(command)
    proposal = IntentProposal(
        schema_version="1",
        policy_version="reviewed-disposition-v1",
        origin=IntentProposalOrigin.MANUAL_ADJUDICATION,
        intent=command.intent,
        category=command.category.strip() if command.category else None,
        confidence=None,
        evidence=(f"reviewed-command:{command_digest}",),
    )
    decision = dependencies.disposition_policy.decide(
        _statement_transaction(txn),
        proposal=proposal,
        context=DispositionContext(
            counter_account_id=counter_account.id,
            counter_account_type=counter_account.type.value,
        ),
        mode=DispositionMode.ENFORCE,
    )
    if decision.status is not DispositionStatus.AUTHORITATIVE or not decision.should_apply:
        if decision.reason_code == "intent_counter_account_conflict":
            raise ReviewedDispositionError("Reviewed intent is incompatible with the counter-account type")
        raise ReviewedDispositionError(f"Reviewed disposition is not postable: {decision.reason_code}")

    occurred_at = datetime.now(UTC)
    execution_id = f"reviewed-disposition:{txn.id}:{command_digest}"
    candidate_record, _invariant_record, _guard_record, disposition_record = build_disposition_trace_records(
        user_id=user_id,
        execution_id=execution_id,
        occurred_at=occurred_at,
        transaction=_statement_transaction(txn),
        proposal=proposal,
        decision=decision,
    )
    current_decision = await dependencies.trace_emitter.repository.current_decision(
        disposition_record.scope,
        disposition_record.lineage,
    )
    if current_decision is not None:
        current_parents = []
        for parent_id in current_decision.parent_ids:
            current_parents.append(await dependencies.trace_emitter.repository.get(current_decision.scope, parent_id))
        manual_observation = next(
            (
                parent
                for parent in current_parents
                if parent is not None
                and parent.assertion.kind == "economic_intent"
                and parent.authority.provenance == "manual"
            ),
            None,
        )
        if manual_observation is not None:
            if manual_observation.evidence_manifest_digest != candidate_record.evidence_manifest_digest:
                raise ReviewedDispositionError(
                    "Reviewed disposition is incompatible with the already-recorded decision"
                )
            existing_entry = await _find_existing_entry(db, user_id=user_id, transaction_id=txn.id)
            if existing_entry is None:
                if await _find_legacy_source_entry(db, user_id=user_id, transaction_id=txn.id):
                    raise ReviewedDispositionError(
                        "A legacy unanchored source journal entry must be corrected or voided before review"
                    )
                raise RuntimeError("Recorded reviewed disposition is missing its source journal entry")
            return existing_entry

    if await _find_existing_entry(db, user_id=user_id, transaction_id=txn.id):
        raise ReviewedDispositionError("A source journal entry already exists; reconcile that entry instead")
    if await _find_legacy_source_entry(db, user_id=user_id, transaction_id=txn.id):
        raise ReviewedDispositionError(
            "A legacy unanchored source journal entry must be corrected or voided before review"
        )

    emitted_records = await emit_disposition_trace_records(
        emitter=dependencies.trace_emitter,
        user_id=user_id,
        execution_id=execution_id,
        occurred_at=occurred_at,
        transaction=_statement_transaction(txn),
        proposal=proposal,
        decision=decision,
    )

    await _ensure_statement_custody_account(db, txn=txn, user_id=user_id)

    try:
        from src.platform import require_base_currency

        return await create_entry_from_txn(
            db,
            txn,
            user_id=user_id,
            base_currency=require_base_currency(base_currency),
            auto_post=True,
            source_type=JournalEntrySourceType.USER_CONFIRMED,
            disposition=decision,
            counter_account=counter_account,
            source_decision=emitted_records[-1],
            trace_emitter=dependencies.trace_emitter,
        )
    except ValueError as exc:
        raise ReviewedDispositionError(str(exc)) from exc
