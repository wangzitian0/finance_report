"""EPIC-018 Phase 2: Correction Service for feedback learning loop."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.source_vocabulary import ClassificationStatus
from src.extraction.orm.ai_feedback import AiFeedback
from src.extraction.orm.correction import CorrectionLog
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.layer3 import TransactionClassification
from src.ledger import Account
from src.observability import get_logger
from src.platform import ResourceNotFoundError

if TYPE_CHECKING:
    from src.extraction.orm.statement_summary import StatementSummary

logger = get_logger(__name__)


async def _resolve_statement_for_transaction(
    db: AsyncSession,
    *,
    user_id: UUID,
    txn: AtomicTransaction,
    for_update: bool = False,
) -> StatementSummary | None:
    """Resolve the parent StatementSummary for an AtomicTransaction."""
    from src.extraction.orm.statement_summary import StatementSummary

    doc_ids: list[UUID] = []
    source_docs = txn.source_documents
    if isinstance(source_docs, list):
        for doc in source_docs:
            if isinstance(doc, dict) and "doc_id" in doc:
                try:
                    doc_ids.append(UUID(str(doc["doc_id"])))
                except (ValueError, TypeError):
                    pass
    elif isinstance(source_docs, dict) and "doc_id" in source_docs:
        try:
            doc_ids.append(UUID(str(source_docs["doc_id"])))
        except (ValueError, TypeError):
            pass

    if doc_ids:
        stmt_query = (
            select(StatementSummary)
            .where(
                StatementSummary.user_id == user_id,
                StatementSummary.uploaded_document_id.in_(doc_ids),
            )
            .order_by(StatementSummary.created_at.desc())
            .limit(1)
        )
        if for_update:
            stmt_query = stmt_query.with_for_update(key_share=True)
        result = await db.execute(stmt_query)
        statement = result.scalar_one_or_none()
        if statement is not None:
            return statement

        from src.extraction.orm.layer1 import UploadedDocument

        doc_result = await db.execute(select(UploadedDocument.file_hash).where(UploadedDocument.id.in_(doc_ids)))
        file_hashes = [h for h in doc_result.scalars().all() if h]
        if file_hashes:
            hash_query = (
                select(StatementSummary)
                .where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.file_hash.in_(file_hashes),
                )
                .order_by(StatementSummary.created_at.desc())
                .limit(1)
            )
            if for_update:
                hash_query = hash_query.with_for_update(key_share=True)
            stmt_result = await db.execute(hash_query)
            statement = stmt_result.scalar_one_or_none()
            if statement is not None:
                return statement

    return None


async def record_correction(
    db: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    corrected_category: str,
    corrected_account_id: UUID | None = None,
    supersede_transfer_legs: Callable[[AsyncSession, UUID, UUID, str], Awaitable[None]] | None = None,
    repost_approved_statement: (
        Callable[[AsyncSession, StatementSummary, UUID, list[AtomicTransaction]], Awaitable[None]] | None
    ) = None,
) -> CorrectionLog:
    """Record a user correction to a transaction category.

    Categories are no longer pre-suggested at extraction time, so
    ``original_category`` is left unset and only the user-corrected
    category is recorded.
    """
    # Fetch the atomic transaction with ownership verification
    result = await db.execute(
        select(AtomicTransaction)
        .where(AtomicTransaction.id == transaction_id)
        .where(AtomicTransaction.user_id == user_id)
    )
    txn = result.scalar_one_or_none()
    if not txn:
        raise ResourceNotFoundError(f"Transaction {transaction_id} not found")

    if corrected_account_id is not None:
        account_result = await db.execute(
            select(Account.id).where(Account.id == corrected_account_id).where(Account.user_id == user_id)
        )
        if account_result.scalar_one_or_none() is None:
            raise ResourceNotFoundError(f"Account {corrected_account_id} not found")

    # Lock StatementSummary -> AtomicTransaction -> ClassificationRule/TransactionClassification -> Account (#3055).
    statement = await _resolve_statement_for_transaction(db, user_id=user_id, txn=txn, for_update=True)
    await db.execute(
        select(AtomicTransaction.id)
        .where(AtomicTransaction.id == transaction_id, AtomicTransaction.user_id == user_id)
        .with_for_update(key_share=True)
    )

    from src.extraction.extension.transaction_classification import (
        apply_user_transaction_correction,
        parse_corrected_category,
    )

    canonical_category = parse_corrected_category({"category": corrected_category}).value
    original_category, resolved_account_id = await apply_user_transaction_correction(
        db,
        user_id=user_id,
        txn=txn,
        corrected_category=canonical_category,
        corrected_account_id=corrected_account_id,
    )

    if corrected_account_id is not None:
        await db.execute(
            select(Account.id)
            .where(Account.id == corrected_account_id)
            .where(Account.user_id == user_id)
            .with_for_update(read=True, key_share=True)
        )

    correction = CorrectionLog(
        user_id=user_id,
        transaction_id=transaction_id,
        original_category=original_category,
        corrected_category=canonical_category,
        corrected_account_id=resolved_account_id,
        transaction_description=txn.description,
    )
    db.add(correction)
    await db.flush()

    # Reclassify posted entry / supersede transfer legs and repost if statement is approved (#2423)
    from src.extraction.base.source_vocabulary import BankStatementStatus

    if statement is not None and statement.status == BankStatementStatus.APPROVED:
        from src.ledger import JournalEntry, JournalEntryStatus, current_anchored_journal_entries, void_journal_entry

        existing_entries: list[JournalEntry] = []
        anchored_stmt = current_anchored_journal_entries(
            user_id=user_id,
            target_kind="journal_command",
            target_id=f"statement-transaction:{txn.id}",
        ).where(JournalEntry.status != JournalEntryStatus.VOID)
        for entry in (await db.execute(anchored_stmt)).scalars().all():
            if entry not in existing_entries:
                existing_entries.append(entry)

        source_stmt = (
            select(JournalEntry)
            .where(JournalEntry.user_id == user_id)
            .where(JournalEntry.source_id == txn.id)
            .where(JournalEntry.status != JournalEntryStatus.VOID)
        )
        for entry in (await db.execute(source_stmt)).scalars().all():
            if entry not in existing_entries:
                existing_entries.append(entry)

        for existing_entry in existing_entries:
            await void_journal_entry(
                db,
                existing_entry.id,
                reason=f"Category corrected to {corrected_category}",
                user_id=user_id,
                allow_reconciled=True,
            )

        if supersede_transfer_legs is not None:
            await supersede_transfer_legs(
                db,
                user_id,
                txn.id,
                f"Category corrected to {corrected_category}",
            )

        if repost_approved_statement is not None:
            await repost_approved_statement(db, statement, user_id, [txn])

    logger.info(
        "Correction recorded",
        user_id=str(user_id),
        transaction_id=str(transaction_id),
        corrected=corrected_category,
    )

    return correction


def _normalize_desc(text: str | None) -> str:
    return " ".join((text or "").strip().casefold().split())


def _desc_tokens(text: str | None) -> set[str]:
    return {tok for tok in _normalize_desc(text).split() if len(tok) >= 3}


async def get_few_shot_examples(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int = 10,
    current_descriptions: Sequence[str] = (),
) -> list[dict]:
    """Return latest confirmed user decisions and explicit rejections, prioritizing matching merchants."""
    corr_rows = (
        await db.execute(
            select(
                CorrectionLog.original_category,
                CorrectionLog.corrected_category,
                CorrectionLog.transaction_description,
                CorrectionLog.created_at,
                AtomicTransaction.direction,
            )
            .outerjoin(AtomicTransaction, CorrectionLog.transaction_id == AtomicTransaction.id)
            .where(CorrectionLog.user_id == user_id)
            .order_by(desc(CorrectionLog.created_at), desc(CorrectionLog.id))
            .limit(100)
        )
    ).all()

    confirmed_rows = (
        await db.execute(
            select(
                AtomicTransaction.description,
                AtomicTransaction.direction,
                TransactionClassification.tags,
                TransactionClassification.updated_at,
            )
            .join(AtomicTransaction, TransactionClassification.atomic_txn_id == AtomicTransaction.id)
            .where(
                AtomicTransaction.user_id == user_id,
                TransactionClassification.status == ClassificationStatus.APPLIED,
                or_(
                    TransactionClassification.tags["accepted_by_user"].astext == "true",
                    TransactionClassification.tags["corrected_by_user"].astext == "true",
                ),
            )
            .order_by(desc(TransactionClassification.updated_at), desc(TransactionClassification.id))
            .limit(100)
        )
    ).all()

    rejected_rows = (
        await db.execute(
            select(
                AtomicTransaction.description,
                AtomicTransaction.direction,
                TransactionClassification.tags,
                AiFeedback.created_at,
            )
            .join(TransactionClassification, AiFeedback.suggestion_id == TransactionClassification.id)
            .join(AtomicTransaction, TransactionClassification.atomic_txn_id == AtomicTransaction.id)
            .where(AiFeedback.user_id == user_id, AiFeedback.action == "reject")
            .order_by(desc(AiFeedback.created_at), desc(AiFeedback.id))
            .limit(50)
        )
    ).all()

    candidates: list[tuple[datetime | None, int, dict[str, object]]] = []
    for row in corr_rows:
        direction = row.direction.value if row.direction is not None and hasattr(row.direction, "value") else None
        candidates.append(
            (
                row.created_at,
                3,
                {
                    "description": row.transaction_description or "",
                    **({"direction": direction} if direction else {}),
                    "original_category": row.original_category or "Other",
                    "corrected_category": str(row.corrected_category).strip(),
                },
            )
        )
    for row in confirmed_rows:
        tags = row.tags if isinstance(row.tags, dict) else {}
        cat = str(tags.get("category") or "").strip()
        if not cat:
            continue
        direction = row.direction.value if hasattr(row.direction, "value") else str(row.direction)
        candidates.append(
            (
                row.updated_at,
                2,
                {
                    "description": row.description or "",
                    "direction": direction,
                    "original_category": "AI_SUGGESTION",
                    "corrected_category": cat,
                },
            )
        )
    for row in rejected_rows:
        tags = row.tags if isinstance(row.tags, dict) else {}
        rejected_cat = str(tags.get("category") or "").strip()
        if not rejected_cat:
            continue
        direction = row.direction.value if hasattr(row.direction, "value") else str(row.direction)
        candidates.append(
            (
                row.created_at,
                1,
                {
                    "description": row.description or "",
                    "direction": direction,
                    "original_category": rejected_cat,
                    "rejected_category": rejected_cat,
                },
            )
        )

    if not candidates:
        return []

    def _ts_key(entry: tuple[datetime | None, int, dict[str, object]]) -> tuple[float, int]:
        ts, prio, _ = entry
        return (ts.timestamp() if ts is not None else 0.0, prio)

    candidates.sort(key=_ts_key, reverse=True)

    # Keep only the latest decision per normalized description + direction so newer corrections supersede old ones.
    seen_patterns: set[tuple[str, str]] = set()
    unique_examples: list[dict[str, object]] = []
    for _, _, example in candidates:
        norm_desc = _normalize_desc(str(example.get("description") or ""))
        if not norm_desc:
            continue
        dir_key = str(example.get("direction") or "")
        key = (norm_desc, dir_key)
        if key in seen_patterns:
            continue
        seen_patterns.add(key)
        unique_examples.append(example)

    if current_descriptions:
        target_tokens = {tok for desc_text in current_descriptions for tok in _desc_tokens(desc_text)}
        unique_examples.sort(
            key=lambda ex: 0 if (_desc_tokens(str(ex.get("description") or "")) & target_tokens) else 1
        )

    return unique_examples[:limit]
