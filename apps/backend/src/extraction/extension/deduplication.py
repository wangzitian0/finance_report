from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import STATEMENT_SOURCE_TYPES, JournalEntrySourceType, text_digest
from src.extraction.base.source_vocabulary import DocumentStatus, DocumentType, TransactionDirection
from src.extraction.base.types import ExtractedTransactionRow, extract_source_document_ids
from src.extraction.extension.source_document_links import atomic_txn_matches_document
from src.extraction.extension.source_lifecycle import SourceIdentityCommand, resolve_source_identity
from src.extraction.extension.transaction_identity import (
    TransactionIdentityReviewRequired,
    bind_transaction_identity,
    resolve_transaction_identity,
    source_custody_scope,
    versioned_transaction_hash,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import (
    AtomicTransaction,
    AtomicTransactionSourceDocument,
)
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import has_posted_entries_for_source_ids_query, list_opening_positions
from src.observability import get_logger
from src.platform import is_unique_violation

logger = get_logger(__name__)


def _source_document_list(value: object) -> list[dict[str, str]]:
    """Normalize legacy JSON lineage into the only shape this module writes."""
    if not isinstance(value, list):
        return []
    documents: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        doc_id = item.get("doc_id")
        doc_type = item.get("doc_type")
        if isinstance(doc_id, str) and isinstance(doc_type, str):
            documents.append({"doc_id": doc_id, "doc_type": doc_type})
    return documents


def _decimal_key(value: Decimal) -> str:
    """Canonical scale-independent Decimal string for dedup hashing."""
    return format(value.normalize(), "f")


class DeduplicationService:
    """Manage Layer 2 deduplicated atomic transactions with hash-based upsert."""

    @staticmethod
    def calculate_transaction_hash(
        user_id: UUID,
        txn_date: date,
        amount: Decimal,
        direction: TransactionDirection,
        description: str,
        reference: str | None = None,
        balance_after: Decimal | None = None,
        occurrence_index: int = 0,
        *,
        currency: str | None = None,
        custody_scope: str | None = None,
    ) -> str:
        """Compute SHA-256 dedup hash preserving legacy index-0 disambiguator (#1254)."""
        balance_key = _decimal_key(balance_after) if balance_after is not None else ""
        disambiguator = (
            (balance_key if balance_after is not None else "#0")
            if occurrence_index == 0
            else f"{balance_key}#{occurrence_index}"
        )
        legacy_hash = text_digest(
            "|".join(
                [
                    str(user_id),
                    txn_date.isoformat(),
                    _decimal_key(amount),
                    direction.value,
                    description.strip().lower(),
                    reference or "",
                    disambiguator,
                ]
            )
        )
        if currency is not None and custody_scope is not None:
            return versioned_transaction_hash(legacy_hash, currency, custody_scope)
        return legacy_hash

    async def upsert_scoped_atomic_transaction(
        self,
        *,
        db: AsyncSession,
        row: ExtractedTransactionRow,
        source_doc_id: UUID,
        source_doc_type: DocumentType,
        custody_account_id: UUID | None = None,
    ) -> AtomicTransaction:
        """Upsert an atomic transaction, appending source lineage when hash matches."""
        direction = TransactionDirection(row.direction)
        legacy_hash = self.calculate_transaction_hash(
            row.user_id,
            row.txn_date,
            row.amount,
            direction,
            row.description,
            row.reference,
            row.balance_after,
            row.occurrence_index,
        )
        custody_scope = await source_custody_scope(
            db, user_id=row.user_id, document_id=source_doc_id, account_id=custody_account_id
        )
        if row.custody_scope is not None and row.custody_scope != custody_scope:
            raise TransactionIdentityReviewRequired("Transaction identity requires review: source custody changed")
        expected_hash = (
            versioned_transaction_hash(legacy_hash, row.currency, custody_scope)
            if row.custody_scope is not None
            else legacy_hash
        )
        if expected_hash != row.dedup_hash:
            raise ValueError("Extracted transaction dedup hash does not match its typed fields")
        dedup_hash, existing = await resolve_transaction_identity(
            db, user_id=row.user_id, legacy_hash=legacy_hash, currency=row.currency, custody_scope=custody_scope
        )
        source_doc = {"doc_id": str(source_doc_id), "doc_type": source_doc_type.value}

        if existing:
            return await self._merge_existing_atomic_transaction(
                db,
                existing=existing,
                row=row,
                dedup_hash=dedup_hash,
                legacy_hash=legacy_hash,
                custody_scope=custody_scope,
                source_doc=source_doc,
                source_doc_id=source_doc_id,
                source_doc_type=source_doc_type,
            )

        new_txn = AtomicTransaction(
            user_id=row.user_id,
            txn_date=row.txn_date,
            amount=row.amount,
            direction=direction,
            description=row.description,
            reference=row.reference,
            currency=row.currency,
            currency_unresolved=row.currency_unresolved,
            balance_after=row.balance_after,
            dedup_hash=dedup_hash,
            source_documents=[source_doc],
        )
        try:
            async with db.begin_nested():
                db.add(new_txn)
                await db.flush()
                await bind_transaction_identity(
                    db,
                    transaction=new_txn,
                    identity_hash=dedup_hash,
                    legacy_hash=legacy_hash,
                    custody_scope=custody_scope,
                )
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            dedup_hash, existing = await resolve_transaction_identity(
                db, user_id=row.user_id, legacy_hash=legacy_hash, currency=row.currency, custody_scope=custody_scope
            )
            if existing is None:
                existing = (
                    await db.execute(
                        select(AtomicTransaction).where(
                            AtomicTransaction.user_id == row.user_id,
                            AtomicTransaction.dedup_hash == dedup_hash,
                        )
                    )
                ).scalar_one_or_none()
            if existing is None:
                raise
            return await self._merge_existing_atomic_transaction(
                db,
                existing=existing,
                row=row,
                dedup_hash=dedup_hash,
                legacy_hash=legacy_hash,
                custody_scope=custody_scope,
                source_doc=source_doc,
                source_doc_id=source_doc_id,
                source_doc_type=source_doc_type,
            )

        await self._upsert_transaction_source_link(
            db,
            user_id=row.user_id,
            atomic_txn_id=new_txn.id,
            source_doc_id=source_doc_id,
            source_doc_type=source_doc_type,
            ordinal=0,
        )
        return new_txn

    async def _merge_existing_atomic_transaction(
        self,
        db: AsyncSession,
        *,
        existing: AtomicTransaction,
        row: ExtractedTransactionRow,
        dedup_hash: str,
        legacy_hash: str,
        custody_scope: str,
        source_doc: dict[str, str],
        source_doc_id: UUID,
        source_doc_type: DocumentType,
    ) -> AtomicTransaction:
        await bind_transaction_identity(
            db, transaction=existing, identity_hash=dedup_hash, legacy_hash=legacy_hash, custody_scope=custody_scope
        )
        source_docs = _source_document_list(existing.source_documents)
        if source_doc not in source_docs:
            source_docs.append(source_doc)
            existing.source_documents = source_docs
            await db.flush()
        await self._upsert_transaction_source_link(
            db,
            user_id=row.user_id,
            atomic_txn_id=existing.id,
            source_doc_id=source_doc_id,
            source_doc_type=source_doc_type,
            ordinal=source_docs.index(source_doc) if source_doc in source_docs else 0,
        )
        return existing

    async def _upsert_transaction_source_link(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        atomic_txn_id: UUID,
        source_doc_id: UUID,
        source_doc_type: DocumentType,
        ordinal: int,
    ) -> None:
        document = await db.get(UploadedDocument, source_doc_id)
        if document is None or document.user_id != user_id:
            return

        existing = await db.get(AtomicTransactionSourceDocument, (atomic_txn_id, source_doc_id))
        if existing is not None:
            existing.doc_type = source_doc_type.value
            existing.ordinal = ordinal
            await db.flush()
            return

        try:
            async with db.begin_nested():
                db.add(
                    AtomicTransactionSourceDocument(
                        atomic_txn_id=atomic_txn_id,
                        uploaded_document_id=source_doc_id,
                        doc_type=source_doc_type.value,
                        ordinal=ordinal,
                    )
                )
                await db.flush()
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            winner = await db.get(AtomicTransactionSourceDocument, (atomic_txn_id, source_doc_id))
            if winner is None:
                raise
            winner.doc_type = source_doc_type.value
            winner.ordinal = ordinal
            await db.flush()


async def dual_write_layer2(
    db: AsyncSession,
    user_id: UUID,
    statement: StatementSummary,
    transactions: list[ExtractedTransactionRow],
    *,
    file_path: Path | None = None,
    original_filename: str | None = None,
    document_type: DocumentType | None = None,
    extraction_metadata: dict[str, Any] | None = None,
    envelope_only: bool = False,
    new_result_payload: dict[str, Any] | None = None,
) -> None:
    """Persist ODS document, Layer-2 atomic transactions, and conformed StatementSummary."""
    if any(not isinstance(txn, ExtractedTransactionRow) for txn in transactions):
        raise TypeError(
            "dual_write_layer2 requires ExtractedTransactionRow values; "
            "ORM rows do not carry a reproducible occurrence_index"
        )

    dedup_service = DeduplicationService()
    doc_type = document_type or DocumentType.BANK_STATEMENT
    file_hash = statement.file_hash
    effective_metadata = extraction_metadata if extraction_metadata is not None else statement.extraction_metadata
    if effective_metadata is not None:
        statement.extraction_metadata = effective_metadata

    try:
        await _check_reparse_identity_conflicts(
            db,
            user_id,
            file_hash,
            effective_metadata,
            sub_account_key=statement.sub_account_key or "",
            new_result_payload=new_result_payload,
        )
        uploaded_doc, document_created = await resolve_source_identity(
            db,
            SourceIdentityCommand(
                user_id=user_id,
                file_path=str(file_path) if file_path else file_hash,
                file_hash=file_hash,
                original_filename=original_filename or file_hash,
                document_type=doc_type,
            ),
        )
        if not document_created:
            uploaded_doc.original_filename = original_filename or uploaded_doc.original_filename
            uploaded_doc.document_type = doc_type

        canonical_statement = await _persist_conform_statement_summary(
            db=db,
            user_id=user_id,
            file_hash=file_hash,
            statement=statement,
            effective_metadata=effective_metadata,
            uploaded_doc=uploaded_doc,
        )
        await db.flush()
        layer2_count = (
            await _upsert_layer2_transactions(
                db=db,
                user_id=user_id,
                transactions=transactions,
                uploaded_doc=uploaded_doc,
                doc_type=doc_type,
                statement_account_id=canonical_statement.account_id,
                dedup_service=dedup_service,
            )
            if not envelope_only
            else 0
        )
        await db.flush()
        logger.info(
            "Dual write to Layer 2 completed",
            uploaded_doc_id=str(uploaded_doc.id),
            statement_summary_id=str(canonical_statement.id),
            layer2_transactions=layer2_count,
        )
    except TransactionIdentityReviewRequired:
        raise
    except Exception as e:
        logger.error(
            "Dual write to Layer 2 FAILED - data integrity compromised",
            error=str(e),
            error_type=type(e).__name__,
            user_id=str(user_id),
            file_hash=file_hash,
            layer2_transactions=len(transactions),
        )
        raise RuntimeError(f"Failed to write to Layer 2: {e}") from e


async def _check_reparse_identity_conflicts(
    db: AsyncSession,
    user_id: UUID,
    file_hash: str,
    effective_metadata: dict[str, Any] | None,
    *,
    sub_account_key: str = "",
    new_result_payload: dict[str, Any] | None = None,
) -> None:
    """Changing an already-posted source needs the explicit correction/void lifecycle."""
    prior = await db.scalar(
        select(StatementSummary)
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.file_hash == file_hash,
            StatementSummary.sub_account_key == sub_account_key,
        )
        .limit(1)
    )
    if prior is None or prior.uploaded_document_id is None:
        return

    source_record = (
        await db.get(StatementExtractionResultRecord, prior.current_extraction_result_id)
        if prior.current_extraction_result_id
        else None
    )
    valid_source_record = (
        source_record
        if source_record is not None and source_record.user_id == user_id and source_record.statement_id == prior.id
        else None
    )
    old_payload = valid_source_record.payload if valid_source_record is not None else None
    new_payload = new_result_payload
    if old_payload == new_payload:
        return

    if valid_source_record is not None:
        for position in await list_opening_positions(db, user_id=user_id, as_of=date.max):
            source_decision = position.source_decision
            if (
                position.account_id == prior.account_id
                and source_decision is not None
                and source_decision.target.kind in {"statement_extraction_result", "reviewed_statement_envelope"}
                and source_decision.target.id == valid_source_record.payload.get("result_id")
            ):
                raise TransactionIdentityReviewRequired(
                    "Changed source-backed opening requires correction review before reparse; existing source and stock were preserved"
                )
    prior_ids = select(AtomicTransaction.id).where(
        AtomicTransaction.user_id == user_id,
        atomic_txn_matches_document(prior.uploaded_document_id),
    )
    posted = await has_posted_entries_for_source_ids_query(
        db,
        user_id=user_id,
        source_types=(*STATEMENT_SOURCE_TYPES, JournalEntrySourceType.SYSTEM),
        source_ids_query=prior_ids,
    )
    if posted:
        raise TransactionIdentityReviewRequired(
            "Changed posted source requires correction review before reparse; existing journal entries were preserved"
        )


async def ensure_txn_source_document_links(
    db: AsyncSession,
    *,
    user_id: UUID,
    transactions: list[AtomicTransaction],
) -> None:
    """Backfill AtomicTransactionSourceDocument links from legacy JSON source_documents when missing."""
    if not transactions:
        return
    doc_ids = list(
        dict.fromkeys(did for txn in transactions for did in extract_source_document_ids(txn.source_documents))
    )
    if not doc_ids:
        return
    docs_by_id = {
        doc.id: doc
        for doc in (
            await db.execute(
                select(UploadedDocument).where(UploadedDocument.user_id == user_id, UploadedDocument.id.in_(doc_ids))
            )
        )
        .scalars()
        .all()
    }
    pairs = [
        (txn.id, doc.id, doc.document_type.value)
        for txn in transactions
        for did in extract_source_document_ids(txn.source_documents)
        if (doc := docs_by_id.get(did)) is not None
    ]
    if not pairs:
        return
    existing = {
        (r[0], r[1])
        for r in (
            await db.execute(
                select(
                    AtomicTransactionSourceDocument.atomic_txn_id,
                    AtomicTransactionSourceDocument.uploaded_document_id,
                ).where(
                    AtomicTransactionSourceDocument.atomic_txn_id.in_({t for t, _, _ in pairs}),
                    AtomicTransactionSourceDocument.uploaded_document_id.in_({d for _, d, _ in pairs}),
                )
            )
        ).all()
    }
    added = False
    for txn_id, doc_id, doc_type_val in pairs:
        if (txn_id, doc_id) not in existing:
            db.add(
                AtomicTransactionSourceDocument(
                    atomic_txn_id=txn_id,
                    uploaded_document_id=doc_id,
                    doc_type=doc_type_val,
                    ordinal=0,
                )
            )
            existing.add((txn_id, doc_id))
            added = True
    if added:
        await db.flush()


async def _upsert_layer2_transactions(
    db: AsyncSession,
    *,
    user_id: UUID,
    transactions: list[ExtractedTransactionRow],
    uploaded_doc: UploadedDocument,
    doc_type: DocumentType,
    statement_account_id: UUID | None,
    dedup_service: DeduplicationService,
) -> int:
    """Upsert atomic transactions and relational source document links."""
    _ = user_id
    layer2_count = 0
    for txn in transactions:
        await dedup_service.upsert_scoped_atomic_transaction(
            db=db,
            row=txn,
            source_doc_id=uploaded_doc.id,
            source_doc_type=doc_type,
            custody_account_id=statement_account_id,
        )
        layer2_count += 1
    return layer2_count


def _apply_conform_statement_summary_update(
    existing: StatementSummary,
    *,
    statement: StatementSummary,
    sub_key: str,
    effective_metadata: dict[str, Any] | None,
    uploaded_doc: UploadedDocument,
) -> StatementSummary:
    existing.sub_account_key = sub_key
    existing.account_id = statement.account_id if statement.account_id is not None else existing.account_id
    existing.institution = statement.institution
    existing.account_last4 = statement.account_last4
    existing.currency = statement.currency
    existing.period_start = statement.period_start
    existing.period_end = statement.period_end
    existing.opening_balance = statement.opening_balance
    existing.closing_balance = statement.closing_balance
    existing.currency_balances = statement.currency_balances
    existing.extraction_metadata = effective_metadata
    existing.confidence_score = statement.confidence_score
    existing.balance_validated = statement.balance_validated
    existing.validation_error = statement.validation_error
    existing.status = statement.status
    # parse_document builds a fresh StatementSummary and sets stage1_status there, but this
    # reused envelope is the row that gets persisted. Mirror the freshly-computed
    # pending-review marker onto it, without clobbering a state that was already reviewed
    # (approved/rejected) on a re-parse.
    if existing.stage1_status is None:
        existing.stage1_status = statement.stage1_status
    existing.uploaded_document_id = uploaded_doc.id
    return existing


async def _persist_conform_statement_summary(
    db: AsyncSession,
    *,
    user_id: UUID,
    file_hash: str,
    statement: StatementSummary,
    effective_metadata: dict[str, Any] | None,
    uploaded_doc: UploadedDocument,
) -> StatementSummary:
    """DWD conform: bind the confirmed envelope to its ODS document and persist."""
    sub_key = statement.sub_account_key or ""
    existing = (
        await db.execute(
            select(StatementSummary)
            .where(StatementSummary.user_id == user_id)
            .where(StatementSummary.file_hash == file_hash)
            .where(StatementSummary.sub_account_key == sub_key)
        )
    ).scalar_one_or_none()
    if existing is not None and existing is not statement:
        resolved = _apply_conform_statement_summary_update(
            existing,
            statement=statement,
            sub_key=sub_key,
            effective_metadata=effective_metadata,
            uploaded_doc=uploaded_doc,
        )
        db.add(resolved)
    else:
        statement.sub_account_key = sub_key
        statement.uploaded_document_id = uploaded_doc.id
        try:
            async with db.begin_nested():
                db.add(statement)
                await db.flush()
            resolved = statement
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            winner = (
                await db.execute(
                    select(StatementSummary)
                    .where(StatementSummary.user_id == user_id)
                    .where(StatementSummary.file_hash == file_hash)
                    .where(StatementSummary.sub_account_key == sub_key)
                )
            ).scalar_one_or_none()
            if winner is None:
                raise
            resolved = _apply_conform_statement_summary_update(
                winner,
                statement=statement,
                sub_key=sub_key,
                effective_metadata=effective_metadata,
                uploaded_doc=uploaded_doc,
            )
            db.add(resolved)

    # Reaching here means the parse succeeded and its facts are persisted, so the ODS document
    # advances out of 'uploaded'. Without this the status never progresses and every document
    # appears perpetually un-processed.
    uploaded_doc.status = DocumentStatus.COMPLETED
    db.add(uploaded_doc)
    return resolved
