"""EPIC-018 Phase 2: Correction Service for feedback learning loop."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.orm.correction import CorrectionLog
from src.extraction.orm.layer2 import AtomicTransaction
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

    from src.extraction.extension.transaction_classification import apply_user_transaction_correction

    original_category, resolved_account_id = await apply_user_transaction_correction(
        db,
        user_id=user_id,
        txn=txn,
        corrected_category=corrected_category,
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
        corrected_category=corrected_category,
        corrected_account_id=resolved_account_id,
        transaction_description=txn.description,
    )
    db.add(correction)
    await db.flush()

    # Reclassify posted entry / supersede transfer legs and repost if statement is approved (#2423)
    from src.extraction.base.source_vocabulary import BankStatementStatus

    if statement is not None and statement.status == BankStatementStatus.APPROVED:
        from src.ledger import JournalEntry, JournalEntryStatus, current_anchored_journal_entries
        from src.ledger.extension.repository import void_journal_entry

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


async def get_few_shot_examples(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int = 10,
) -> list[dict]:
    """Get few-shot correction examples directly from the database for prompt injection.

    Returns the most common correction patterns formatted for the AI prompt.
    """
    # Query recent corrections grouped by pattern
    query = (
        select(
            CorrectionLog.original_category,
            CorrectionLog.corrected_category,
            CorrectionLog.transaction_description,
            func.count(CorrectionLog.id).label("count"),
        )
        .where(CorrectionLog.user_id == user_id)
        .group_by(
            CorrectionLog.original_category,
            CorrectionLog.corrected_category,
            CorrectionLog.transaction_description,
        )
        .order_by(func.count(CorrectionLog.id).desc())
        .limit(50)
    )
    result = await db.execute(query)
    rows = result.all()

    if not rows:
        return []

    # Deduplicate by normalized merchant/description + corrected category so distinct merchants
    # never collapse into one example when original_category is None (#3279).
    seen_patterns: set[tuple[str, str]] = set()
    examples: list[dict] = []

    for row in rows:
        normalized_desc = " ".join((row.transaction_description or "").strip().casefold().split())
        pattern = (normalized_desc, row.corrected_category)
        if pattern in seen_patterns:
            continue
        seen_patterns.add(pattern)

        example = {
            "description": row.transaction_description or "",
            "original_category": row.original_category or "Other",
            "corrected_category": row.corrected_category,
        }
        examples.append(example)
        if len(examples) >= limit:
            break

    return examples
