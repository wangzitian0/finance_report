"""Typed read and idempotent snapshot-insert ports for extraction persistence."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import Numeric, Select, String, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from src.extraction.base.read_models import (
    AtomicPositionColumnLimits,
    AtomicPositionFact,
    AtomicOutflow,
    AtomicTransactionAnomalyMetrics,
    AtomicTransactionView,
    StatementConfidenceRow,
    StatementDataQualityRow,
    StatementSummaryView,
)
from src.extraction.base.source_vocabulary import AssetType, BankStatementStatus, TransactionDirection
from src.extraction.extension.source_document_links import (
    list_atomic_txn_source_document_ids_batch,
    load_relational_txn_source_links,
)
from src.extraction.extension.transaction_membership import effective_statement_transaction_filter
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicPosition, AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.platform import get_owned_or_raise, paginate


def _to_position_fact(row: Any) -> AtomicPositionFact:
    return AtomicPositionFact(
        id=row.id,
        snapshot_date=row.snapshot_date,
        asset_identifier=row.asset_identifier,
        broker=row.broker,
        quantity=row.quantity,
        market_value=row.market_value,
        cost_basis=getattr(row, "cost_basis", None),
        unit_cost=getattr(row, "unit_cost", None),
        currency=row.currency,
        asset_type=getattr(row, "asset_type", None),
        sector=getattr(row, "sector", None),
        geography=getattr(row, "geography", None),
        source_documents=getattr(row, "source_documents", None),
    )


def atomic_position_column_limits() -> AtomicPositionColumnLimits:
    """Return length and numeric precision bounds declared on ``AtomicPosition``."""
    columns = AtomicPosition.__table__.c
    str_lengths = {
        field: cast(String, columns[field].type).length
        for field in ("asset_identifier", "broker", "currency", "sector", "geography")
    }
    numeric_precisions: dict[str, tuple[int, int] | None] = {}
    for field in ("quantity", "market_value", "cost_basis", "unit_cost"):
        numeric = cast(Numeric, columns[field].type)
        numeric_precisions[field] = (
            (numeric.precision, numeric.scale) if numeric.precision is not None and numeric.scale is not None else None
        )
    return AtomicPositionColumnLimits(
        str_lengths=str_lengths,
        numeric_precisions=numeric_precisions,
    )


async def insert_atomic_position_if_absent(
    db: AsyncSession,
    *,
    user_id: UUID,
    snapshot_date: date,
    asset_identifier: str,
    broker: str | None,
    quantity: Decimal,
    market_value: Decimal,
    cost_basis: Decimal | None,
    unit_cost: Decimal | None,
    currency: str,
    asset_type: AssetType | None,
    sector: str | None,
    geography: str | None,
    dedup_hash: str,
    source_documents: dict[str, Any],
) -> bool:
    """Insert an ``AtomicPosition`` snapshot when ``dedup_hash`` is absent."""
    insert_result = await db.execute(
        postgresql_insert(AtomicPosition)
        .values(
            user_id=user_id,
            snapshot_date=snapshot_date,
            asset_identifier=asset_identifier,
            broker=broker,
            quantity=quantity,
            market_value=market_value,
            cost_basis=cost_basis,
            unit_cost=unit_cost,
            currency=currency,
            asset_type=asset_type,
            sector=sector,
            geography=geography,
            dedup_hash=dedup_hash,
            source_documents=source_documents,
        )
        .on_conflict_do_nothing(constraint="uq_atomic_positions_user_dedup_hash")
        .returning(AtomicPosition.id)
    )
    return insert_result.scalar_one_or_none() is not None


async def batch_latest_atomic_positions_by_asset(
    db: AsyncSession,
    user_id: UUID,
    asset_identifiers: Collection[str],
    *,
    max_snapshot_date: date | None = None,
) -> dict[str, AtomicPositionFact]:
    """Return latest ``AtomicPositionFact`` keyed by ``asset_identifier``."""
    unique_assets = list(dict.fromkeys(asset_identifiers))
    if not unique_assets:
        return {}
    filters = [
        AtomicPosition.user_id == user_id,
        AtomicPosition.asset_identifier.in_(unique_assets),
    ]
    if max_snapshot_date is not None:
        filters.append(AtomicPosition.snapshot_date <= max_snapshot_date)
    ranked = (
        select(
            AtomicPosition.id,
            func.row_number()
            .over(
                partition_by=AtomicPosition.asset_identifier,
                order_by=[
                    AtomicPosition.snapshot_date.desc(),
                    AtomicPosition.created_at.desc(),
                    AtomicPosition.id.desc(),
                ],
            )
            .label("rn"),
        )
        .where(*filters)
        .subquery()
    )
    rows = (
        (
            await db.execute(
                select(AtomicPosition).join(ranked, AtomicPosition.id == ranked.c.id).where(ranked.c.rn == 1)
            )
        )
        .scalars()
        .all()
    )
    return {row.asset_identifier: _to_position_fact(row) for row in rows}


async def list_latest_atomic_positions_by_asset_broker(
    db: AsyncSession,
    user_id: UUID,
    *,
    asset_identifiers: Collection[str] | None = None,
    as_of_date: date | None = None,
    order_by_asset: bool = False,
) -> list[AtomicPositionFact]:
    """Return latest ``AtomicPositionFact`` per ``(asset_identifier, broker)`` pair."""
    filters = [AtomicPosition.user_id == user_id]
    if asset_identifiers is not None:
        unique_assets = list(dict.fromkeys(asset_identifiers))
        if not unique_assets:
            return []
        filters.append(AtomicPosition.asset_identifier.in_(unique_assets))
    if as_of_date is not None:
        filters.append(AtomicPosition.snapshot_date <= as_of_date)

    ranked = (
        select(
            AtomicPosition.id,
            func.row_number()
            .over(
                partition_by=[AtomicPosition.asset_identifier, AtomicPosition.broker],
                order_by=[
                    AtomicPosition.snapshot_date.desc(),
                    AtomicPosition.created_at.desc(),
                    AtomicPosition.id.desc(),
                ],
            )
            .label("rn"),
        )
        .where(*filters)
        .subquery()
    )
    query = select(AtomicPosition).join(ranked, AtomicPosition.id == ranked.c.id).where(ranked.c.rn == 1)
    if order_by_asset:
        query = query.order_by(AtomicPosition.asset_identifier)
    rows = (await db.execute(query)).scalars().all()
    return [_to_position_fact(row) for row in rows]


async def get_latest_atomic_position_for_asset(
    db: AsyncSession,
    user_id: UUID,
    asset_identifier: str,
    *,
    as_of_date: date,
) -> AtomicPositionFact | None:
    """Return latest ``AtomicPositionFact`` for one asset on or before ``as_of_date``."""
    row = (
        await db.execute(
            select(AtomicPosition)
            .where(
                AtomicPosition.user_id == user_id,
                AtomicPosition.asset_identifier == asset_identifier,
                AtomicPosition.snapshot_date <= as_of_date,
            )
            .order_by(AtomicPosition.snapshot_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return _to_position_fact(row) if row is not None else None


def atomic_position_max_snapshot_date_scalar(user_id: UUID) -> ScalarSelect[date | None]:
    """Return a scalar subquery yielding the user's latest atomic position snapshot date."""
    return select(func.max(AtomicPosition.snapshot_date)).where(AtomicPosition.user_id == user_id).scalar_subquery()


async def list_atomic_position_asset_brokers_for_user(
    db: AsyncSession,
    user_id: UUID,
) -> set[tuple[str, str | None]]:
    """Return distinct ``(asset_identifier, broker)`` pairs with at least one atomic snapshot."""
    rows = (
        await db.execute(
            select(AtomicPosition.asset_identifier, AtomicPosition.broker)
            .where(AtomicPosition.user_id == user_id)
            .distinct()
        )
    ).all()
    return {(str(asset_identifier), broker) for asset_identifier, broker in rows}


async def release_atomic_positions_for_statement(
    db: AsyncSession,
    *,
    user_id: UUID,
    statement_id: UUID,
    uploaded_document_id: UUID | None = None,
) -> list[tuple[str, str | None]]:
    """Detach or delete ``AtomicPosition`` rows sourced from a retired/rejected statement."""
    doc_ids_to_release = {str(statement_id)}
    if uploaded_document_id is not None:
        sibling_active_id = (
            await db.execute(
                select(StatementSummary.id)
                .where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.uploaded_document_id == uploaded_document_id,
                    StatementSummary.id != statement_id,
                    StatementSummary.status.notin_((BankStatementStatus.RETIRED, BankStatementStatus.REJECTED)),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if sibling_active_id is None:
            doc_ids_to_release.add(str(uploaded_document_id))

    rows = (await db.scalars(select(AtomicPosition).where(AtomicPosition.user_id == user_id).with_for_update())).all()
    affected: set[tuple[str, str | None]] = set()
    for row in rows:
        raw_docs = row.source_documents
        if isinstance(raw_docs, dict):
            docs_list = raw_docs.get("documents", [])
        elif isinstance(raw_docs, list):
            docs_list = raw_docs
        else:
            continue
        if not isinstance(docs_list, list) or not docs_list:
            continue
        remaining = [
            item
            for item in docs_list
            if not (isinstance(item, dict) and str(item.get("doc_id") or "") in doc_ids_to_release)
        ]
        if len(remaining) == len(docs_list):
            continue
        affected.add((row.asset_identifier, row.broker))
        if not remaining:
            await db.delete(row)
        elif isinstance(raw_docs, dict):
            row.source_documents = {**raw_docs, "documents": remaining}
        else:
            row.source_documents = remaining

    if affected:
        await db.flush()
    return sorted(affected, key=lambda pair: (pair[0], pair[1] or ""))


async def list_atomic_positions_for_user(
    db: AsyncSession,
    user_id: UUID,
    *,
    asset_identifiers: Collection[str] | None = None,
    as_of_date: date | None = None,
) -> list[AtomicPositionFact]:
    """Return ``AtomicPositionFact`` rows ordered newest snapshot first."""
    filters = [AtomicPosition.user_id == user_id]
    if asset_identifiers is not None:
        unique_assets = list(dict.fromkeys(asset_identifiers))
        if not unique_assets:
            return []
        filters.append(AtomicPosition.asset_identifier.in_(unique_assets))
    if as_of_date is not None:
        filters.append(AtomicPosition.snapshot_date <= as_of_date)

    rows = (
        (
            await db.execute(
                select(AtomicPosition)
                .where(*filters)
                .order_by(AtomicPosition.snapshot_date.desc(), AtomicPosition.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_to_position_fact(row) for row in rows]


async def list_active_statement_summaries_for_data_quality(
    db: AsyncSession,
    user_id: UUID,
) -> list[StatementDataQualityRow]:
    """Return non-retired, non-rejected statements ordered by period start for reporting checks."""
    rows = (
        (
            await db.execute(
                select(StatementSummary)
                .where(
                    StatementSummary.user_id == user_id,
                    StatementSummary.status.not_in((BankStatementStatus.RETIRED, BankStatementStatus.REJECTED)),
                )
                .order_by(StatementSummary.period_start.asc().nulls_last(), StatementSummary.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    results: list[StatementDataQualityRow] = []
    for row in rows:
        raw_caliber = (
            row.extraction_metadata.get("caliber_reconciliation") if isinstance(row.extraction_metadata, dict) else None
        )
        caliber_agreed = (
            raw_caliber.get("agreed")
            if isinstance(raw_caliber, dict) and isinstance(raw_caliber.get("agreed"), bool)
            else None
        )
        results.append(
            StatementDataQualityRow(
                status=row.status,
                period_start=row.period_start,
                period_end=row.period_end,
                account_id=row.account_id,
                institution=row.institution,
                account_last4=row.account_last4,
                closing_balance=row.closing_balance,
                effective_opening_balance_amount=row.effective_opening_balance(),
                currency=row.currency,
                uploaded_document_id=row.uploaded_document_id,
                file_hash=row.file_hash,
                chain_sort_key=row.chain_sort_key(),
                caliber_agreed=caliber_agreed,
                confidence_score=row.confidence_score,
            )
        )
    return results


async def count_pending_statement_summaries(db: AsyncSession, user_id: UUID) -> int:
    """Count statements in uploaded, parsing, or parsed states."""
    return (
        await db.execute(
            select(func.count(StatementSummary.id))
            .where(StatementSummary.user_id == user_id)
            .where(
                StatementSummary.status.in_(
                    [
                        BankStatementStatus.UPLOADED,
                        BankStatementStatus.PARSING,
                        BankStatementStatus.PARSED,
                    ]
                )
            )
        )
    ).scalar_one_or_none() or 0


async def list_atomic_transaction_ids_in_date_range(
    db: AsyncSession,
    user_id: UUID,
    *,
    start_date: date,
    end_date: date,
) -> list[UUID]:
    """Return atomic transaction IDs within an inclusive date window."""
    return list(
        (
            await db.execute(
                select(AtomicTransaction.id).where(
                    AtomicTransaction.user_id == user_id,
                    AtomicTransaction.txn_date >= start_date,
                    AtomicTransaction.txn_date <= end_date,
                )
            )
        )
        .scalars()
        .all()
    )


def _effective_txn_clauses(
    user_id: UUID,
    *,
    statement_id: UUID | None = None,
    include_pending_stage1: bool = True,
    exclude_ids: Collection[UUID] | None = None,
    exclude_subqueries: Sequence[Select[Any]] = (),
) -> list[Any]:
    clauses: list[Any] = [
        effective_statement_transaction_filter(
            user_id,
            statement_id,
            include_pending_stage1=include_pending_stage1,
        )
    ]
    if exclude_ids:
        clauses.append(AtomicTransaction.id.notin_(list(exclude_ids)))
    for subq in exclude_subqueries:
        clauses.append(AtomicTransaction.id.notin_(subq))
    return clauses


async def list_user_atomic_transaction_ids(db: AsyncSession, user_id: UUID) -> list[UUID]:
    """Return all atomic transaction IDs belonging to ``user_id``."""
    return list(
        (await db.execute(select(AtomicTransaction.id).where(AtomicTransaction.user_id == user_id))).scalars().all()
    )


async def filter_owned_atomic_transaction_ids(
    db: AsyncSession,
    user_id: UUID,
    candidate_ids: Collection[UUID],
) -> set[UUID]:
    """Return subset of ``candidate_ids`` owned by ``user_id``."""
    ids = list(dict.fromkeys(candidate_ids))
    if not ids:
        return set()
    return set(
        (
            await db.execute(
                select(AtomicTransaction.id).where(
                    AtomicTransaction.user_id == user_id,
                    AtomicTransaction.id.in_(ids),
                )
            )
        )
        .scalars()
        .all()
    )


async def list_effective_atomic_transaction_ids(
    db: AsyncSession,
    user_id: UUID,
    *,
    statement_id: UUID | None = None,
    include_pending_stage1: bool = True,
) -> list[UUID]:
    """Return effective atomic transaction IDs scoped by optional statement and Stage-1 filter."""
    return list(
        (
            await db.execute(
                select(AtomicTransaction.id).where(
                    effective_statement_transaction_filter(
                        user_id,
                        statement_id,
                        include_pending_stage1=include_pending_stage1,
                    )
                )
            )
        )
        .scalars()
        .all()
    )


async def list_effective_atomic_transactions(
    db: AsyncSession,
    user_id: UUID,
    *,
    statement_id: UUID | None = None,
    include_pending_stage1: bool = True,
    exclude_ids: Collection[UUID] | None = None,
    exclude_subqueries: Sequence[Select[Any]] = (),
    order_by: Literal["txn_date", "id"] = "txn_date",
    limit: int | None = None,
) -> list[AtomicTransactionView]:
    """Return effective atomic transactions with optional exclusions and ordering."""
    order_col = AtomicTransaction.id if order_by == "id" else AtomicTransaction.txn_date
    query = (
        select(AtomicTransaction)
        .where(
            *_effective_txn_clauses(
                user_id,
                statement_id=statement_id,
                include_pending_stage1=include_pending_stage1,
                exclude_ids=exclude_ids,
                exclude_subqueries=exclude_subqueries,
            )
        )
        .order_by(order_col)
    )
    if limit is not None:
        query = query.limit(limit)
    return list(cast(list[AtomicTransactionView], (await db.execute(query)).scalars().all()))


async def count_effective_atomic_transactions(
    db: AsyncSession,
    user_id: UUID,
    *,
    statement_id: UUID | None = None,
    include_pending_stage1: bool = True,
    exclude_ids: Collection[UUID] | None = None,
    exclude_subqueries: Sequence[Select[Any]] = (),
) -> int:
    """Count effective atomic transactions matching optional statement and exclusion filters."""
    return int(
        (
            await db.execute(
                select(func.count(AtomicTransaction.id)).where(
                    *_effective_txn_clauses(
                        user_id,
                        statement_id=statement_id,
                        include_pending_stage1=include_pending_stage1,
                        exclude_ids=exclude_ids,
                        exclude_subqueries=exclude_subqueries,
                    )
                )
            )
        ).scalar_one()
    )


async def list_effective_atomic_transactions_page(
    db: AsyncSession,
    user_id: UUID,
    *,
    statement_id: UUID | None = None,
    include_pending_stage1: bool = True,
    exclude_ids: Collection[UUID] | None = None,
    exclude_subqueries: Sequence[Select[Any]] = (),
    limit: int = 100,
    offset: int = 0,
) -> tuple[Sequence[AtomicTransactionView], int]:
    """Return one paginated slice of effective atomic transactions ordered newest first."""
    query = select(AtomicTransaction).where(
        *_effective_txn_clauses(
            user_id,
            statement_id=statement_id,
            include_pending_stage1=include_pending_stage1,
            exclude_ids=exclude_ids,
            exclude_subqueries=exclude_subqueries,
        )
    )
    items, total = await paginate(db, query, limit=limit, offset=offset, order_by=(AtomicTransaction.txn_date.desc(),))
    return cast(Sequence[AtomicTransactionView], items), total


async def get_atomic_transactions_by_ids(
    db: AsyncSession,
    txn_ids: Collection[UUID],
    *,
    user_id: UUID | None = None,
) -> dict[UUID, AtomicTransactionView]:
    """Batch-load ``AtomicTransactionView`` rows keyed by ID with optional tenant filter."""
    ids = list(dict.fromkeys(txn_ids))
    if not ids:
        return {}
    stmt = select(AtomicTransaction).where(AtomicTransaction.id.in_(ids))
    if user_id is not None:
        stmt = stmt.where(AtomicTransaction.user_id == user_id)
    rows = (await db.execute(stmt)).scalars().all()
    return {row.id: cast(AtomicTransactionView, row) for row in rows}


async def get_atomic_transaction_user_ids(
    db: AsyncSession,
    txn_ids: Collection[UUID],
) -> dict[UUID, UUID]:
    """Batch-load owning ``user_id`` per ``atomic_txn_id``."""
    ids = list(dict.fromkeys(txn_ids))
    if not ids:
        return {}
    rows = (
        await db.execute(select(AtomicTransaction.id, AtomicTransaction.user_id).where(AtomicTransaction.id.in_(ids)))
    ).all()
    return {tid: uid for tid, uid in rows}


async def get_owned_atomic_transaction(
    db: AsyncSession,
    txn_id: UUID,
    user_id: UUID,
    *,
    raise_if_missing: bool = False,
) -> AtomicTransactionView | None:
    """Return an owned atomic transaction, optionally raising ``ResourceNotFoundError``."""
    if raise_if_missing:
        return cast(
            AtomicTransactionView, await get_owned_or_raise(db, AtomicTransaction, txn_id, user_id, name="Transaction")
        )
    row = (
        await db.execute(
            select(AtomicTransaction).where(
                AtomicTransaction.id == txn_id,
                AtomicTransaction.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    return cast(AtomicTransactionView, row) if row is not None else None


async def get_owned_statement_summary(
    db: AsyncSession,
    statement_id: UUID,
    user_id: UUID,
) -> StatementSummaryView:
    """Return an owned statement summary or raise ``ResourceNotFoundError``."""
    return cast(
        StatementSummaryView, await get_owned_or_raise(db, StatementSummary, statement_id, user_id, name="Statement")
    )


async def lock_atomic_transaction(
    db: AsyncSession,
    txn_id: UUID,
    *,
    user_id: UUID | None = None,
) -> UUID | None:
    """Acquire a ``FOR NO KEY UPDATE`` lock on an atomic transaction row."""
    stmt = select(AtomicTransaction.id).where(AtomicTransaction.id == txn_id)
    if user_id is not None:
        stmt = stmt.where(AtomicTransaction.user_id == user_id)
    return (await db.execute(stmt.with_for_update(key_share=True))).scalar_one_or_none()


async def lock_atomic_transactions(
    db: AsyncSession,
    txn_ids: Sequence[UUID],
    *,
    user_id: UUID | None = None,
) -> None:
    """Acquire ``FOR NO KEY UPDATE`` locks on atomic transaction rows in sorted UUID order."""
    ids = sorted(set(txn_ids))
    if not ids:
        return
    stmt = select(AtomicTransaction.id).where(AtomicTransaction.id.in_(ids))
    if user_id is not None:
        stmt = stmt.where(AtomicTransaction.user_id == user_id)
    await db.execute(stmt.order_by(AtomicTransaction.id).with_for_update(key_share=True))


async def lock_effective_atomic_transactions(
    db: AsyncSession,
    user_id: UUID,
    txn_ids: Sequence[UUID],
) -> dict[UUID, AtomicTransactionView]:
    """Acquire ``FOR NO KEY UPDATE`` on effective transactions in sorted UUID order (#3055)."""
    if not txn_ids:
        return {}
    rows = (
        (
            await db.execute(
                select(AtomicTransaction)
                .where(AtomicTransaction.id.in_(txn_ids))
                .where(effective_statement_transaction_filter(user_id))
                .order_by(AtomicTransaction.id)
                .with_for_update(key_share=True)
            )
        )
        .scalars()
        .all()
    )
    return {row.id: cast(AtomicTransactionView, row) for row in rows}


async def lock_effective_transactions_statements_many(
    db: AsyncSession,
    user_id: UUID,
    transactions: Sequence[AtomicTransactionView],
) -> None:
    """Lock parent ``StatementSummary`` rows of ``transactions`` in sorted UUID order (#3055)."""
    doc_ids_by_txn = await list_atomic_txn_source_document_ids_batch(db, transactions)
    doc_ids: set[UUID] = {doc_id for ids in doc_ids_by_txn.values() for doc_id in ids}
    if not doc_ids:
        return
    await db.execute(
        select(StatementSummary.id)
        .join(UploadedDocument, StatementSummary.uploaded_document_id == UploadedDocument.id)
        .where(StatementSummary.user_id == user_id)
        .where(UploadedDocument.id.in_(sorted(doc_ids)))
        .order_by(StatementSummary.id)
        .with_for_update(key_share=True)
    )


async def lock_effective_atomic_transaction(
    db: AsyncSession,
    user_id: UUID,
    txn_id: UUID,
) -> AtomicTransactionView | None:
    """Acquire ``FOR NO KEY UPDATE`` on an effective transaction row and return its view."""
    row = (
        await db.execute(
            select(AtomicTransaction)
            .where(AtomicTransaction.id == txn_id)
            .where(effective_statement_transaction_filter(user_id))
            .with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    return cast(AtomicTransactionView, row) if row is not None else None


async def lock_effective_transaction_statements(
    db: AsyncSession,
    user_id: UUID,
    txn_id: UUID,
) -> None:
    """Lock parent ``StatementSummary`` rows of an effective transaction to preserve lock order."""
    txn = (
        await db.execute(
            select(AtomicTransaction)
            .where(AtomicTransaction.id == txn_id)
            .where(effective_statement_transaction_filter(user_id))
        )
    ).scalar_one_or_none()
    if txn is None:
        return
    relational = await load_relational_txn_source_links(db, [txn.id])
    if txn.id in relational:
        doc_ids = list(dict.fromkeys(doc_id for doc_id, _dt in relational[txn.id]))
    else:
        doc_ids = (await list_atomic_txn_source_document_ids_batch(db, [txn])).get(txn.id, [])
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


async def find_statement_by_uploaded_doc_ids(
    db: AsyncSession,
    user_id: UUID,
    doc_ids: Sequence[UUID],
) -> StatementSummaryView | None:
    """Find a user-owned statement linked directly to any of ``doc_ids``."""
    row = (
        await db.execute(
            select(StatementSummary)
            .join(UploadedDocument, StatementSummary.uploaded_document_id == UploadedDocument.id)
            .where(StatementSummary.user_id == user_id)
            .where(UploadedDocument.id.in_(doc_ids))
            .limit(1)
        )
    ).scalar_one_or_none()
    return cast(StatementSummaryView, row) if row is not None else None


async def find_statement_for_document_ids(
    db: AsyncSession,
    user_id: UUID,
    doc_ids: Sequence[UUID],
    *,
    for_update: bool = False,
) -> StatementSummaryView | None:
    """Resolve the newest statement matching ``doc_ids`` directly or by uploaded document file hash."""
    if not doc_ids:
        return None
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
    statement = (await db.execute(stmt_query)).scalar_one_or_none()
    if statement is not None:
        return cast(StatementSummaryView, statement)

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
        statement = (await db.execute(hash_query)).scalar_one_or_none()
        if statement is not None:
            return cast(StatementSummaryView, statement)
    return None


async def list_uploaded_doc_account_map(
    db: AsyncSession,
    user_id: UUID,
) -> list[tuple[UUID, UUID | None, UUID]]:
    """Return ``(uploaded_document_id, account_id, statement_id)`` tuples for consistency checks."""
    rows = (
        await db.execute(
            select(
                StatementSummary.uploaded_document_id,
                StatementSummary.account_id,
                StatementSummary.id,
            ).where(
                StatementSummary.user_id == user_id,
                StatementSummary.uploaded_document_id.is_not(None),
            )
        )
    ).all()
    return [(doc_id, account_id, stmt_id) for doc_id, account_id, stmt_id in rows if doc_id is not None]


async def list_statement_confidence_rows(
    db: AsyncSession,
    user_id: UUID,
) -> list[StatementConfidenceRow]:
    """Return non-retired statement confidence metadata rows for correction replay."""
    rows = (
        await db.execute(
            select(
                StatementSummary.status,
                StatementSummary.confidence_score,
                StatementSummary.balance_validated,
            ).where(
                StatementSummary.user_id == user_id,
                StatementSummary.status != BankStatementStatus.RETIRED,
            )
        )
    ).all()
    return [
        StatementConfidenceRow(
            status=status,
            confidence_score=confidence_score,
            balance_validated=balance_validated,
        )
        for status, confidence_score, balance_validated in rows
    ]


async def get_atomic_transaction_anomaly_metrics(
    db: AsyncSession,
    user_id: UUID,
    *,
    txn_id: UUID | None,
    txn_date: date,
    currency: str,
    direction: TransactionDirection,
    description_pattern: str | None = None,
    outflows_since: date | None = None,
) -> AtomicTransactionAnomalyMetrics:
    """Compute historical amount average and merchant frequency counts for anomaly checks."""
    effective_filter = effective_statement_transaction_filter(user_id)
    lookback_start = txn_date - timedelta(days=30)
    avg_query = (
        select(func.avg(AtomicTransaction.amount))
        .where(effective_filter)
        .where(AtomicTransaction.currency == currency)
        .where(AtomicTransaction.txn_date >= lookback_start)
        .where(AtomicTransaction.txn_date <= txn_date)
        .where(AtomicTransaction.direction == direction)
    )
    if txn_id is not None:
        avg_query = avg_query.where(AtomicTransaction.id != txn_id)
    avg_value = (await db.execute(avg_query)).scalar_one_or_none()
    avg_amount = Decimal(str(avg_value)) if avg_value is not None else None

    daily_count = 0
    history_count = 0
    if description_pattern is not None:
        daily_count = (
            await db.execute(
                select(func.count(AtomicTransaction.id))
                .where(effective_filter)
                .where(AtomicTransaction.currency == currency)
                .where(AtomicTransaction.txn_date == txn_date)
                .where(AtomicTransaction.description.ilike(description_pattern, escape="\\"))
            )
        ).scalar_one_or_none() or 0
        history_start = txn_date - timedelta(days=90)
        history_count = (
            await db.execute(
                select(func.count(AtomicTransaction.id))
                .where(effective_filter)
                .where(AtomicTransaction.currency == currency)
                .where(AtomicTransaction.txn_date >= history_start)
                .where(AtomicTransaction.txn_date <= txn_date)
                .where(AtomicTransaction.description.ilike(description_pattern, escape="\\"))
            )
        ).scalar_one_or_none() or 0

    prior_outflows: tuple[AtomicOutflow, ...] = ()
    if outflows_since is not None:
        rows = await db.execute(
            select(
                AtomicTransaction.id,
                AtomicTransaction.txn_date,
                AtomicTransaction.amount,
                AtomicTransaction.description,
            )
            .where(effective_filter)
            .where(AtomicTransaction.currency == currency)
            .where(AtomicTransaction.direction == TransactionDirection.OUT)
            .where(AtomicTransaction.txn_date >= outflows_since)
            .where(AtomicTransaction.txn_date <= txn_date)
        )
        prior_outflows = tuple(AtomicOutflow(*row) for row in rows)

    return AtomicTransactionAnomalyMetrics(
        avg_amount=avg_amount,
        same_day_desc_count=int(daily_count),
        recent_desc_count=int(history_count),
        prior_outflows=prior_outflows,
    )


async def list_matching_description_atomic_transactions(
    db: AsyncSession,
    user_id: UUID,
    *,
    candidate_ids: Collection[UUID],
    description_pattern: str,
    limit: int = 10,
) -> list[AtomicTransactionView]:
    """Return user transactions matching ``description_pattern`` constrained to ``candidate_ids``."""
    ids = list(dict.fromkeys(candidate_ids))
    if not ids:
        return []
    rows = (
        (
            await db.execute(
                select(AtomicTransaction)
                .where(
                    AtomicTransaction.user_id == user_id,
                    AtomicTransaction.id.in_(ids),
                    AtomicTransaction.description.ilike(description_pattern, escape="\\"),
                )
                .order_by(AtomicTransaction.txn_date.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return list(cast(list[AtomicTransactionView], rows))


__all__ = [
    "atomic_position_column_limits",
    "atomic_position_max_snapshot_date_scalar",
    "batch_latest_atomic_positions_by_asset",
    "count_effective_atomic_transactions",
    "count_pending_statement_summaries",
    "filter_owned_atomic_transaction_ids",
    "find_statement_by_uploaded_doc_ids",
    "find_statement_for_document_ids",
    "get_atomic_transaction_anomaly_metrics",
    "get_atomic_transaction_user_ids",
    "get_atomic_transactions_by_ids",
    "get_latest_atomic_position_for_asset",
    "get_owned_atomic_transaction",
    "get_owned_statement_summary",
    "insert_atomic_position_if_absent",
    "list_active_statement_summaries_for_data_quality",
    "list_atomic_position_asset_brokers_for_user",
    "list_atomic_positions_for_user",
    "list_atomic_transaction_ids_in_date_range",
    "list_effective_atomic_transaction_ids",
    "list_effective_atomic_transactions",
    "list_effective_atomic_transactions_page",
    "list_latest_atomic_positions_by_asset_broker",
    "list_matching_description_atomic_transactions",
    "list_statement_confidence_rows",
    "list_uploaded_doc_account_map",
    "list_user_atomic_transaction_ids",
    "lock_atomic_transaction",
    "lock_effective_atomic_transaction",
    "lock_effective_atomic_transactions",
    "lock_effective_transaction_statements",
    "lock_effective_transactions_statements_many",
    "release_atomic_positions_for_statement",
]
