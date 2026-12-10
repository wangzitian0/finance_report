"""Portfolio-owned trade & asset matching queries."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import TransactionDirection
from src.ledger import posted_journal_entry_ids_subquery
from src.portfolio.orm.portfolio import InvestmentTransaction, InvestmentTransactionType, ManagedPosition


async def known_user_asset_identifiers(
    db: AsyncSession,
    user_id: UUID,
    requested_assets: Collection[str],
) -> set[str]:
    """Return the subset of ``requested_assets`` present in the user's managed positions."""
    if not requested_assets:
        return set()
    rows = await db.scalars(
        select(ManagedPosition.asset_identifier).where(
            ManagedPosition.user_id == user_id,
            ManagedPosition.asset_identifier.in_(requested_assets),
        )
    )
    return set(rows.all())


async def find_matching_posted_investment_trade_entry_id(
    db: AsyncSession,
    user_id: UUID,
    *,
    txn_date: date,
    currency: str,
    direction: TransactionDirection,
    amount: Decimal,
) -> UUID | None:
    """Return the posted journal_entry_id when a posted buy/sell investment transaction matches."""
    expected = (
        InvestmentTransactionType.BUY if direction == TransactionDirection.OUT else InvestmentTransactionType.SELL
    )
    stmt = (
        select(InvestmentTransaction.journal_entry_id)
        .where(
            InvestmentTransaction.user_id == user_id,
            InvestmentTransaction.transaction_date == txn_date,
            InvestmentTransaction.currency == currency,
            InvestmentTransaction.transaction_type == expected,
            InvestmentTransaction.gross_amount == amount,
            InvestmentTransaction.journal_entry_id.in_(posted_journal_entry_ids_subquery(user_id)),
        )
        .order_by(InvestmentTransaction.id)
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def has_matching_posted_investment_trade(
    db: AsyncSession,
    user_id: UUID,
    *,
    txn_date: date,
    currency: str,
    direction: TransactionDirection,
    amount: Decimal,
) -> bool:
    """Return True when a posted buy/sell investment transaction already matches this statement movement."""
    return (
        await find_matching_posted_investment_trade_entry_id(
            db,
            user_id,
            txn_date=txn_date,
            currency=currency,
            direction=direction,
            amount=amount,
        )
        is not None
    )


async def import_payload_brokerage_positions(
    db: AsyncSession,
    *,
    user_id: UUID,
    payload: dict[str, Any],
    filename: str | None,
    source_document_id: str | None,
    import_service: Any,
) -> dict[str, Any]:
    """Import brokerage positions from a raw payload and flush within caller transaction."""
    result = await import_service.import_positions(
        db,
        user_id=user_id,
        payload=payload,
        filename=filename,
        source_document_id=source_document_id,
    )
    await db.flush()
    return dict(result.__dict__)


__all__ = [
    "find_matching_posted_investment_trade_entry_id",
    "has_matching_posted_investment_trade",
    "import_payload_brokerage_positions",
    "known_user_asset_identifiers",
]
