"""Explicit, auditable posting command for an unmatched statement transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType, TraceEmitter, canonical_json_digest
from src.extraction import (
    DispositionContext,
    DispositionMode,
    DispositionPolicy,
    DispositionStatus,
    IntentProposal,
    IntentProposalOrigin,
    StatementSummary,
    StatementTransaction,
    UploadedDocument,
    build_disposition_trace_records,
    create_entry_from_txn,
    effective_statement_transaction_filter,
    emit_disposition_trace_records,
)
from src.extraction.orm.layer2 import AtomicTransaction
from src.platform import ResourceNotFoundError
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    Account,
    AccountType,
    JournalEntry,
    JournalEntryAuthorityState,
    JournalEntryStatus,
    current_anchored_journal_entries,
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


def _statement_transaction(txn: AtomicTransaction) -> StatementTransaction:
    return StatementTransaction(
        transaction_id=txn.id,
        transaction_date=txn.txn_date,
        amount=txn.amount,
        currency=txn.currency,
        direction=txn.direction,
        description=txn.description,
    )


async def _ensure_statement_custody_account(
    db: AsyncSession,
    *,
    txn: AtomicTransaction,
    user_id: UUID,
) -> None:
    doc_ids = [
        UUID(str(entry["doc_id"]))
        for entry in (txn.source_documents or [])
        if isinstance(entry, dict) and entry.get("doc_id")
    ]
    result = await db.execute(
        select(StatementSummary)
        .join(UploadedDocument, StatementSummary.uploaded_document_id == UploadedDocument.id)
        .where(StatementSummary.user_id == user_id)
        .where(UploadedDocument.id.in_(doc_ids))
        .limit(1)
    )
    statement = result.scalar_one_or_none()
    if statement is None or statement.account_id is not None:
        return

    currency = (statement.currency or txn.currency or "SGD").strip().upper()
    institution = (statement.institution or "").strip() or "Statement Account"
    account_name = (
        f"{institution} *{statement.account_last4.strip()}"
        if statement.account_last4 and statement.account_last4.strip()
        else institution
    )
    existing_result = await db.execute(
        select(Account)
        .where(Account.user_id == user_id)
        .where(Account.name == account_name)
        .where(Account.type == AccountType.ASSET)
        .where(Account.currency == currency)
        .where(Account.is_active.is_(True))
        .where((Account.code.is_(None)) | (Account.code != PROCESSING_ACCOUNT_CODE))
        .order_by(Account.created_at, Account.id)
        .limit(1)
    )
    bank_account = existing_result.scalar_one_or_none()
    if bank_account is None:
        bank_account = Account(
            user_id=user_id,
            name=account_name,
            type=AccountType.ASSET,
            currency=currency,
            code="AUTO-BANK",
            description=f"Created from reviewed disposition on statement {statement.id}",
        )
        db.add(bank_account)
        await db.flush()
    statement.account_id = bank_account.id
    await db.flush()


async def _find_existing_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntry | None:
    result = await db.execute(
        current_anchored_journal_entries(
            user_id=user_id,
            target_kind="journal_command",
            target_id=f"statement-transaction:{transaction_id}",
        )
        # A source id by itself is historical metadata, not a proof that the
        # reviewed financial command was accepted. Only the generic anchored
        # writer can establish this command target.
        .where(JournalEntry.status != JournalEntryStatus.VOID)
        .limit(1)
        .with_for_update()
    )
    return result.scalar_one_or_none()


async def _find_legacy_source_entry(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
) -> JournalEntry | None:
    """Find historical source metadata that must be corrected before re-posting."""
    result = await db.execute(
        select(JournalEntry)
        .where(JournalEntry.user_id == user_id)
        .where(JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES))
        .where(JournalEntry.source_id == transaction_id)
        .where(JournalEntry.decision_authority_state == JournalEntryAuthorityState.LEGACY_UNPROVEN)
        .where(JournalEntry.status != JournalEntryStatus.VOID)
        .limit(1)
        .with_for_update()
    )
    return result.scalar_one_or_none()


async def _lock_txn_statements(db: AsyncSession, *, user_id: UUID, transaction_id: UUID) -> None:
    """Acquire StatementSummary locks before AtomicTransaction to keep global lock order (#3055)."""
    source_docs = await db.scalar(
        select(AtomicTransaction.source_documents)
        .where(AtomicTransaction.id == transaction_id)
        .where(effective_statement_transaction_filter(user_id))
    )
    doc_ids: list[UUID] = []
    for entry in source_docs or []:
        if isinstance(entry, dict) and entry.get("doc_id"):
            try:
                doc_ids.append(UUID(str(entry["doc_id"])))
            except (TypeError, ValueError):
                continue
    if not doc_ids:
        return
    await db.execute(
        select(StatementSummary.id)
        .join(UploadedDocument, StatementSummary.uploaded_document_id == UploadedDocument.id)
        .where(StatementSummary.user_id == user_id)
        .where(UploadedDocument.id.in_(doc_ids))
        .order_by(StatementSummary.id)
        .with_for_update(key_share=True)
    )


async def submit_reviewed_disposition(
    db: AsyncSession,
    *,
    transaction_id: UUID,
    user_id: UUID,
    command: ReviewedDispositionCommand,
    dependencies: ReviewedDispositionDependencies,
    base_currency: str | None = None,
) -> JournalEntry:
    """Append one reviewed causal decision and post its single source entry.

    Follows the global lock order: StatementSummary -> AtomicTransaction ->
    ReconciliationMatch -> Account (FOR KEY SHARE on Account so concurrent
    postings to one shared counter account never deadlock, #3055).
    """
    await _lock_txn_statements(db, user_id=user_id, transaction_id=transaction_id)
    transaction_result = await db.execute(
        select(AtomicTransaction)
        .where(AtomicTransaction.id == transaction_id)
        .where(effective_statement_transaction_filter(user_id))
        .with_for_update(key_share=True)  # a classify run inserts an answer for this row and takes FOR KEY SHARE on it
    )
    txn = transaction_result.scalar_one_or_none()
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

    counter_result = await db.execute(
        select(Account)
        .where(Account.id == command.counter_account_id)
        .where(Account.user_id == user_id)
        .with_for_update(read=True, key_share=True)
    )
    counter_account = counter_result.scalar_one_or_none()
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
