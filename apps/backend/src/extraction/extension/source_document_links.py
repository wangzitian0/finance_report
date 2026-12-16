"""Relational source-document readers for AtomicTransaction with N-1 JSONB fallback."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from src.extraction.base.read_models import AtomicTransactionView
from src.extraction.base.source_vocabulary import DocumentType
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionSourceDocument


def _normalize_doc_type(doc_type: DocumentType | str | None) -> str | None:
    if doc_type is None:
        return None
    return doc_type.value if isinstance(doc_type, DocumentType) else doc_type


def atomic_txn_matches_document(uploaded_document_id: UUID) -> ColumnElement[bool]:
    """Match an AtomicTransaction linked to ``uploaded_document_id`` via link table, with JSONB fallback."""
    has_any_link = exists(select(1).where(AtomicTransactionSourceDocument.atomic_txn_id == AtomicTransaction.id))
    has_doc_link = exists(
        select(1).where(
            AtomicTransactionSourceDocument.atomic_txn_id == AtomicTransaction.id,
            AtomicTransactionSourceDocument.uploaded_document_id == uploaded_document_id,
        )
    )
    return or_(
        has_doc_link,
        and_(
            ~has_any_link,
            AtomicTransaction.source_documents.contains([{"doc_id": str(uploaded_document_id)}]),
        ),
    )


def atomic_txn_matches_any_document(uploaded_document_ids: Sequence[UUID]) -> ColumnElement[bool]:
    """Match an AtomicTransaction linked to any of ``uploaded_document_ids`` via link table, with JSONB fallback."""
    unique_ids = list(dict.fromkeys(uploaded_document_ids))
    if not unique_ids:
        return AtomicTransaction.id.is_(None)
    has_any_link = exists(select(1).where(AtomicTransactionSourceDocument.atomic_txn_id == AtomicTransaction.id))
    has_doc_link = exists(
        select(1).where(
            AtomicTransactionSourceDocument.atomic_txn_id == AtomicTransaction.id,
            AtomicTransactionSourceDocument.uploaded_document_id.in_(unique_ids),
        )
    )
    return or_(
        has_doc_link,
        and_(
            ~has_any_link,
            or_(*[AtomicTransaction.source_documents.contains([{"doc_id": str(doc_id)}]) for doc_id in unique_ids]),
        ),
    )


def _extract_legacy_source_links(source_documents: object) -> list[tuple[UUID, str | None]]:
    if isinstance(source_documents, dict):
        source_documents = source_documents.get("documents", [])
    if not isinstance(source_documents, list):
        return []
    links: list[tuple[UUID, str | None]] = []
    seen: set[UUID] = set()
    for entry in source_documents:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("doc_id")
        if not raw:
            continue
        try:
            doc_id = UUID(str(raw))
        except (ValueError, TypeError):
            continue
        if doc_id not in seen:
            seen.add(doc_id)
            raw_type = entry.get("doc_type")
            links.append((doc_id, str(raw_type) if raw_type is not None else None))
    return links


def filter_source_links_by_doc_type(
    links: Sequence[tuple[UUID, str | None]],
    *,
    doc_type: DocumentType | str | None = None,
) -> list[UUID]:
    """Return ordered unique document UUIDs matching ``doc_type`` (allowing untyped legacy entries)."""
    target_type = _normalize_doc_type(doc_type)
    ordered: list[UUID] = []
    seen: set[UUID] = set()
    for doc_id, entry_type in links:
        if target_type is not None and entry_type is not None and entry_type != target_type:
            continue
        if doc_id not in seen:
            seen.add(doc_id)
            ordered.append(doc_id)
    return ordered


async def load_relational_txn_source_links(
    db: AsyncSession,
    txn_ids: Sequence[UUID],
) -> dict[UUID, list[tuple[UUID, str | None]]]:
    """Load ordered ``(uploaded_document_id, doc_type)`` links from ``atomic_transaction_source_documents``."""
    unique_ids = list(dict.fromkeys(txn_ids))
    if not unique_ids:
        return {}
    rows = (
        await db.execute(
            select(
                AtomicTransactionSourceDocument.atomic_txn_id,
                AtomicTransactionSourceDocument.uploaded_document_id,
                AtomicTransactionSourceDocument.doc_type,
            )
            .where(AtomicTransactionSourceDocument.atomic_txn_id.in_(unique_ids))
            .order_by(
                AtomicTransactionSourceDocument.atomic_txn_id.asc(),
                AtomicTransactionSourceDocument.ordinal.asc(),
                AtomicTransactionSourceDocument.uploaded_document_id.asc(),
            )
        )
    ).all()
    by_txn: dict[UUID, list[tuple[UUID, str | None]]] = {}
    for atomic_txn_id, doc_id, doc_type in rows:
        by_txn.setdefault(atomic_txn_id, []).append((doc_id, doc_type))
    return by_txn


async def list_atomic_txn_source_links_batch(
    db: AsyncSession,
    transactions: Sequence[AtomicTransactionView | AtomicTransaction],
) -> dict[UUID, list[tuple[UUID, str | None]]]:
    """Resolve ``(doc_id, doc_type)`` pairs per transaction from link table, with JSONB fallback."""
    txn_ids = [txn.id for txn in transactions if getattr(txn, "id", None) is not None]
    relational = await load_relational_txn_source_links(db, txn_ids)
    result: dict[UUID, list[tuple[UUID, str | None]]] = {}
    for txn in transactions:
        tid = getattr(txn, "id", None)
        if tid is None:
            continue
        if tid in relational:
            result[tid] = relational[tid]
        else:
            result[tid] = _extract_legacy_source_links(getattr(txn, "source_documents", None))
    return result


async def list_atomic_txn_source_document_ids_batch(
    db: AsyncSession,
    transactions: Sequence[AtomicTransactionView | AtomicTransaction],
    *,
    doc_type: DocumentType | str | None = None,
) -> dict[UUID, list[UUID]]:
    """Resolve ordered source ``UploadedDocument`` UUIDs per transaction from link table, with JSONB fallback."""
    links_by_txn = await list_atomic_txn_source_links_batch(db, transactions)
    return {tid: filter_source_links_by_doc_type(links, doc_type=doc_type) for tid, links in links_by_txn.items()}


async def list_atomic_txn_source_document_ids(
    db: AsyncSession,
    txn: AtomicTransactionView | AtomicTransaction,
    *,
    doc_type: DocumentType | str | None = None,
) -> list[UUID]:
    """Resolve ordered source ``UploadedDocument`` UUIDs for one transaction from link table, with JSONB fallback."""
    tid = getattr(txn, "id", None)
    if tid is None:
        return filter_source_links_by_doc_type(
            _extract_legacy_source_links(getattr(txn, "source_documents", None)),
            doc_type=doc_type,
        )
    by_txn = await list_atomic_txn_source_document_ids_batch(db, [txn], doc_type=doc_type)
    return by_txn.get(tid, [])
