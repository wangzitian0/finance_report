"""Typed read ports for extraction persistence, and the one write of the snapshots that files list."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Numeric, String, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from src.extraction.base.read_models import (
    AtomicPositionColumnLimits,
    AtomicPositionFact,
    StatementConfidenceRow,
    StatementDataQualityRow,
)
from src.extraction.base.source_vocabulary import BankStatementStatus
from src.extraction.orm.layer2 import AtomicPosition
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary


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
        # A broker that no longer holds it states no price.
        AtomicPosition.quantity != 0,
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
                # A broker that no longer holds it states no price.
                AtomicPosition.quantity != 0,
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


async def first_held_dates(db: AsyncSession, user_id: UUID) -> dict[tuple[str, str | None], date]:
    """The first date on which a snapshot holds each ``(asset_identifier, broker)`` pair."""
    rows = await db.execute(
        select(AtomicPosition.asset_identifier, AtomicPosition.broker, func.min(AtomicPosition.snapshot_date))
        .where(AtomicPosition.user_id == user_id, AtomicPosition.quantity != 0)
        .group_by(AtomicPosition.asset_identifier, AtomicPosition.broker)
    )
    return {(asset_identifier, broker): first for asset_identifier, broker, first in rows}


@dataclass(frozen=True, slots=True)
class BrokerFile:
    """One brokerage statement, in any state."""

    # The ids by which a snapshot can name this file.
    ids: frozenset[str]
    status: BankStatementStatus
    institution: str | None
    # The own account of the file, as the book settles it. An approved file has one.
    account_id: UUID | None
    on: date | None
    uploaded_at: datetime
    positions: tuple[dict[str, Any], ...]


async def list_broker_files(db: AsyncSession, user_id: UUID) -> list[BrokerFile]:
    """Every brokerage statement of the user with the holdings of its current reading."""
    found = await db.execute(
        select(StatementSummary, StatementExtractionResultRecord.payload)
        .join(
            StatementExtractionResultRecord,
            StatementExtractionResultRecord.id == StatementSummary.current_extraction_result_id,
        )
        .where(
            StatementSummary.user_id == user_id,
            StatementExtractionResultRecord.payload["source_type"].astext == "brokerage_statement",
        )
    )
    return [
        BrokerFile(
            ids=frozenset(str(value) for value in (of.id, of.uploaded_document_id) if value),
            status=of.status,
            institution=of.institution,
            account_id=of.account_id,
            on=of.period_end,
            uploaded_at=of.created_at,
            positions=tuple(payload.get("positions") or ()),
        )
        for of, payload in found
    ]


async def replace_file_positions(
    db: AsyncSession, user_id: UUID, wanted: dict[str, dict[str, Any]], *, keep: Collection[str]
) -> list[tuple[str, str | None]]:
    """Make the snapshots that name a file equal ``wanted``, keyed by ``dedup_hash``.

    A snapshot that names no file is typed and stays. So does one of a file in ``keep``. Returns the
    ``(asset_identifier, broker)`` pairs that lost a snapshot.
    """
    wanted = dict(wanted)
    gone: set[tuple[str, str | None]] = set()
    for row in await db.scalars(select(AtomicPosition).where(AtomicPosition.user_id == user_id).with_for_update()):
        stored = row.source_documents
        documents = stored.get("documents", []) if isinstance(stored, dict) else stored or []
        named = {str(item["doc_id"]) for item in documents if isinstance(item, dict) and item.get("doc_id")}
        values = wanted.pop(row.dedup_hash, None)
        if not named:
            continue
        if values is not None:
            for field, value in values.items():
                setattr(row, field, value)
        elif named.isdisjoint(keep):
            gone.add((row.asset_identifier, row.broker))
            await db.delete(row)
    db.add_all(AtomicPosition(user_id=user_id, dedup_hash=key, **values) for key, values in wanted.items())
    await db.flush()
    return sorted(gone, key=lambda pair: (pair[0], pair[1] or ""))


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


__all__ = [
    "atomic_position_column_limits",
    "atomic_position_max_snapshot_date_scalar",
    "batch_latest_atomic_positions_by_asset",
    "count_pending_statement_summaries",
    "get_latest_atomic_position_for_asset",
    "first_held_dates",
    "BrokerFile",
    "list_broker_files",
    "replace_file_positions",
    "list_active_statement_summaries_for_data_quality",
    "list_atomic_position_asset_brokers_for_user",
    "list_atomic_positions_for_user",
    "list_latest_atomic_positions_by_asset_broker",
    "list_statement_confidence_rows",
]
