"""Shared portfolio and atomic position test constructors."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from src.extraction.orm.layer2 import AtomicPosition
from src.portfolio.orm.portfolio import CostBasisMethod, ManagedPosition, PositionStatus


def _make_managed_position(
    user_id,
    account_id,
    asset_identifier: str = "AAPL",
    quantity: Decimal = Decimal("100"),
    cost_basis: Decimal = Decimal("10000.00"),
    currency: str = "SGD",
    acquisition_date: date | None = None,
    status: PositionStatus = PositionStatus.ACTIVE,
    cost_basis_method: CostBasisMethod = CostBasisMethod.FIFO,
) -> ManagedPosition:
    return ManagedPosition(
        user_id=user_id,
        account_id=account_id,
        asset_identifier=asset_identifier,
        quantity=quantity,
        cost_basis=cost_basis,
        currency=currency,
        acquisition_date=acquisition_date or date.today() - timedelta(days=60),
        status=status,
        cost_basis_method=cost_basis_method,
    )


def _make_atomic_position(
    user_id,
    asset_identifier: str = "AAPL",
    broker: str = "Investment Account",
    quantity: Decimal = Decimal("100"),
    market_value: Decimal = Decimal("12000.00"),
    currency: str = "SGD",
    snapshot_date: date | None = None,
    sector: str | None = None,
    geography: str | None = None,
    asset_type: str | None = None,
    dedup_hash: str | None = None,
    source_documents: dict | list | None = None,
) -> AtomicPosition:
    snap_date = snapshot_date or date.today()
    return AtomicPosition(
        user_id=user_id,
        snapshot_date=snap_date,
        asset_identifier=asset_identifier,
        broker=broker,
        quantity=quantity,
        market_value=market_value,
        currency=currency,
        sector=sector,
        geography=geography,
        asset_type=asset_type,
        dedup_hash=dedup_hash or f"{asset_identifier}_{snap_date}_{broker}",
        source_documents={} if source_documents is None else source_documents,
    )
