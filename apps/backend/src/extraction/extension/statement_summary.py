"""DWD custody-account resolution (EPIC-011 PR-B).

``resolve_custody_account_id`` is the DWD-native lookup the reconciliation
transfer-detection path uses: given a Layer-2 ``AtomicTransaction``, resolve its
custody account from the ``StatementSummary`` conform via the source document.

The ``StatementSummary`` conform is now written directly by the ingestion pipeline
(``ExtractionService.parse_document`` + ``dual_write_layer2``), so the legacy
``BankStatement`` -> ``StatementSummary`` mirror (``sync_statement_summary``) is gone.

Also holds ``get_statement_event_sources`` (consumed directly by the
``workflow`` domain package), returning a plain read-model shape owned by
extraction rather than leaking the ``StatementSummary`` ORM instance.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.base.source_vocabulary import BankStatementStatus, ClassificationStatus, DocumentType
from src.extraction.base.types import extract_source_document_ids
from src.extraction.extension.transaction_membership import effective_statement_transaction_filter
from src.extraction.extension.statement_validation import pending_stage1_review_filter
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.layer3 import TransactionClassification
from src.extraction.orm.statement_summary import StatementSummary
from src.platform import paginate


@dataclass(frozen=True)
class StatementEventSource:
    """Extraction-owned statement read shape consumed by workflow derivation."""

    id: UUID
    user_id: UUID
    uploaded_document_id: UUID | None
    file_hash: str
    status: str
    stage1_status: str | None
    created_at: datetime
    updated_at: datetime | None
    stage1_reviewed_at: datetime | None


async def resolve_custody_account_id(db: AsyncSession, atomic_txn: AtomicTransaction) -> UUID | None:
    """Resolve the custody account for a Layer-2 atomic transaction via the conform.

    Walks ``atomic_txn.source_documents -> UploadedDocument -> StatementSummary`` and
    returns the confirmed custody ``account_id`` of the **first** source document (in
    source-document order) that has one. Returns ``None`` when no source statement has
    a confirmed custody account.
    """
    doc_ids = extract_source_document_ids(atomic_txn.source_documents, doc_type=DocumentType.BANK_STATEMENT.value)
    if not doc_ids:
        return None

    # doc_id -> file_hash for the source documents.
    doc_hash_rows = (
        await db.execute(
            select(UploadedDocument.id, UploadedDocument.file_hash).where(
                UploadedDocument.user_id == atomic_txn.user_id,
                UploadedDocument.id.in_(doc_ids),
            )
        )
    ).all()
    hash_by_doc_id = {doc_id: file_hash for doc_id, file_hash in doc_hash_rows}
    if not hash_by_doc_id:
        return None

    # file_hash -> confirmed custody account.
    account_rows = (
        await db.execute(
            select(StatementSummary.file_hash, StatementSummary.account_id).where(
                StatementSummary.user_id == atomic_txn.user_id,
                StatementSummary.file_hash.in_(hash_by_doc_id.values()),
                StatementSummary.account_id.isnot(None),
            )
        )
    ).all()
    account_by_hash = {file_hash: account_id for file_hash, account_id in account_rows}

    # Preserve source-document order: first source with a confirmed account wins.
    for doc_id in doc_ids:
        account_id = account_by_hash.get(hash_by_doc_id.get(doc_id))
        if account_id is not None:
            return account_id
    return None


async def get_statement_event_sources(db: AsyncSession, user_id: UUID) -> list[StatementEventSource]:
    """Read model for workflow event derivation.

    Returns every ``StatementSummary`` row for the user as the plain
    ``StatementEventSource`` shape instead of leaking the ORM class or enum
    types. Ordered by creation so workflow does not need a second sort.
    """
    result = await db.execute(
        select(StatementSummary).where(StatementSummary.user_id == user_id).order_by(StatementSummary.created_at)
    )
    return [
        StatementEventSource(
            id=statement.id,
            user_id=statement.user_id,
            uploaded_document_id=statement.uploaded_document_id,
            file_hash=statement.file_hash,
            status=statement.status.value,
            stage1_status=statement.stage1_status.value if statement.stage1_status is not None else None,
            created_at=statement.created_at,
            updated_at=statement.updated_at,
            stage1_reviewed_at=statement.stage1_reviewed_at,
        )
        for statement in result.scalars().all()
    ]


async def list_user_statement_summaries(
    db: AsyncSession,
    user_id: UUID,
    *,
    status: str | None = None,
    limit: int = 20,
) -> list[StatementSummary]:
    """List non-retired statement summaries owned by ``user_id`` ordered newest first."""
    from src.extraction.base.source_vocabulary import BankStatementStatus

    stmt = (
        select(StatementSummary)
        .where(
            StatementSummary.user_id == user_id,
            StatementSummary.status != BankStatementStatus.RETIRED,
        )
        .order_by(StatementSummary.created_at.desc(), StatementSummary.id.desc())
        .limit(max(1, min(limit, 100)))
    )
    if status:
        stmt = stmt.where(StatementSummary.status == BankStatementStatus(status))
    return list((await db.scalars(stmt)).all())


async def get_active_statement_by_id(db: AsyncSession, statement_id: UUID, user_id: UUID) -> StatementSummary | None:
    """Return a non-retired statement summary owned by ``user_id`` or None."""
    return (
        await db.execute(
            select(StatementSummary).where(
                StatementSummary.id == statement_id,
                StatementSummary.user_id == user_id,
                StatementSummary.status != BankStatementStatus.RETIRED,
            )
        )
    ).scalar_one_or_none()


async def has_duplicate_statement_hash(db: AsyncSession, user_id: UUID, file_hash: str) -> bool:
    """Return True if ``user_id`` already uploaded a statement with ``file_hash``."""
    return (
        await db.execute(
            select(StatementSummary.id)
            .where(StatementSummary.user_id == user_id, StatementSummary.file_hash == file_hash)
            .limit(1)
        )
    ).scalar_one_or_none() is not None


async def resolve_uploaded_documents_for_statements(
    db: AsyncSession, statements: Sequence[StatementSummary], user_id: UUID
) -> dict[UUID, UploadedDocument | None]:
    """Batch-resolve uploaded documents for statement rows by ID with file-hash fallback."""
    doc_ids = {s.uploaded_document_id for s in statements if s.uploaded_document_id is not None}
    by_id = (
        {
            d.id: d
            for d in (
                await db.execute(
                    select(UploadedDocument).where(
                        UploadedDocument.user_id == user_id, UploadedDocument.id.in_(doc_ids)
                    )
                )
            ).scalars()
        }
        if doc_ids
        else {}
    )
    resolved: dict[UUID, UploadedDocument | None] = {}
    missing: list[StatementSummary] = []
    for s in statements:
        doc = by_id.get(s.uploaded_document_id) if s.uploaded_document_id is not None else None
        resolved[s.id] = doc
        if doc is None:
            missing.append(s)
    if missing:
        by_hash = {
            d.file_hash: d
            for d in (
                await db.execute(
                    select(UploadedDocument).where(
                        UploadedDocument.user_id == user_id,
                        UploadedDocument.file_hash.in_({s.file_hash for s in missing}),
                    )
                )
            ).scalars()
        }
        for s in missing:
            resolved[s.id] = by_hash.get(s.file_hash)
    return resolved


async def list_statements_page(
    db: AsyncSession,
    user_id: UUID,
    *,
    pending_review_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[StatementSummary], dict[UUID, UploadedDocument | None], int]:
    """Return paginated statement summaries with resolved uploaded documents."""
    if pending_review_only:
        clauses: tuple[Any, ...] = (
            StatementSummary.user_id == user_id,
            StatementSummary.status == BankStatementStatus.PARSED,
            pending_stage1_review_filter(),
        )
    else:
        clauses = (
            StatementSummary.user_id == user_id,
            StatementSummary.status != BankStatementStatus.RETIRED,
        )
    statements, total = await paginate(
        db,
        select(StatementSummary).where(*clauses),
        limit=limit,
        offset=offset,
        order_by=(StatementSummary.created_at.desc(), StatementSummary.id.desc()),
    )
    documents = await resolve_uploaded_documents_for_statements(db, statements, user_id)
    return list(statements), documents, total


async def list_pending_classification_suggestions_page(
    db: AsyncSession,
    user_id: UUID,
    *,
    statement_id: UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[tuple[TransactionClassification, AtomicTransaction]], int]:
    """Return paginated pending AI classification suggestions in the 60-84 confidence band."""
    scope_filter = (
        effective_statement_transaction_filter(user_id, statement_id)
        if statement_id is not None
        else (AtomicTransaction.user_id == user_id)
    )
    cls_filters = (
        TransactionClassification.status == ClassificationStatus.DRAFT,
        TransactionClassification.confidence_score >= 60,
        TransactionClassification.confidence_score < 85,
        func.coalesce(TransactionClassification.tags["corrected_by_user"].astext, "false") != "true",
    )
    total_stmt = (
        select(func.count(TransactionClassification.id))
        .join(AtomicTransaction, TransactionClassification.atomic_txn_id == AtomicTransaction.id)
        .where(scope_filter, *cls_filters)
    )
    total = int((await db.execute(total_stmt)).scalar_one() or 0)
    rows = (
        await db.execute(
            select(TransactionClassification, AtomicTransaction)
            .join(AtomicTransaction, TransactionClassification.atomic_txn_id == AtomicTransaction.id)
            .where(scope_filter, *cls_filters)
            .order_by(TransactionClassification.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return [(cls, txn) for cls, txn in rows], total
