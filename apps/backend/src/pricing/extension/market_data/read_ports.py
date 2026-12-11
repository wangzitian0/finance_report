"""Pricing-owned Typed Read Ports over MarketDataOverride and StockPrice."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.pricing.base.observation import MarketDataOverrideFact, PriceSource, StockPriceFact
from src.pricing.orm.market_data import StockPrice
from src.pricing.orm.market_data_override import MarketDataOverride


async def list_manual_override_prices_on_date(
    db: AsyncSession,
    *,
    user_id: UUID,
    asset_identifiers: Collection[str],
    price_date: date,
) -> dict[str, Decimal]:
    """Load manual price overrides on ``price_date`` for a batch of asset identifiers."""
    if not asset_identifiers:
        return {}
    rows = (
        await db.execute(
            select(MarketDataOverride.asset_identifier, MarketDataOverride.price)
            .where(
                MarketDataOverride.user_id == user_id,
                MarketDataOverride.asset_identifier.in_(asset_identifiers),
                MarketDataOverride.price_date == price_date,
                MarketDataOverride.source == PriceSource.MANUAL,
            )
            .order_by(MarketDataOverride.created_at.desc(), MarketDataOverride.id.desc())
        )
    ).all()
    overrides: dict[str, Decimal] = {}
    for asset_identifier, price in rows:
        overrides.setdefault(asset_identifier, price)
    return overrides


async def get_manual_override_price_on_date(
    db: AsyncSession,
    *,
    user_id: UUID,
    asset_identifier: str,
    price_date: date,
) -> Decimal | None:
    """Return the manual override price for ``asset_identifier`` on ``price_date``, if set."""
    return await db.scalar(
        select(MarketDataOverride.price).where(
            MarketDataOverride.user_id == user_id,
            MarketDataOverride.asset_identifier == asset_identifier,
            MarketDataOverride.price_date == price_date,
            MarketDataOverride.source == PriceSource.MANUAL,
        )
    )


async def get_latest_synced_stock_price(
    db: AsyncSession,
    *,
    symbol: str,
    as_of_date: date,
) -> StockPriceFact | None:
    """Return the latest synced daily stock price on or before ``as_of_date``."""
    row = await db.scalar(
        select(StockPrice)
        .where(StockPrice.symbol == symbol.strip().upper(), StockPrice.price_date <= as_of_date)
        .order_by(
            StockPrice.price_date.desc(),
            StockPrice.created_at.desc(),
            StockPrice.source.asc(),
            StockPrice.currency.asc(),
            StockPrice.id.asc(),
        )
        .limit(1)
    )
    if row is None:
        return None
    return StockPriceFact(
        id=row.id,
        symbol=row.symbol,
        price=row.price,
        currency=row.currency,
        price_date=row.price_date,
        source=row.source,
    )


async def list_latest_synced_stock_prices(
    db: AsyncSession,
    *,
    symbols: Collection[str],
    as_of_date: date,
) -> dict[str, StockPriceFact]:
    """Return latest synced ``StockPriceFact`` on or before ``as_of_date`` per normalized symbol."""
    normalized_symbols = sorted({symbol.strip().upper() for symbol in symbols if symbol.strip()})
    if not normalized_symbols:
        return {}
    ranked = (
        select(
            StockPrice.id,
            func.row_number()
            .over(
                partition_by=StockPrice.symbol,
                order_by=[
                    StockPrice.price_date.desc(),
                    StockPrice.created_at.desc(),
                    StockPrice.source.asc(),
                    StockPrice.currency.asc(),
                    StockPrice.id.asc(),
                ],
            )
            .label("rn"),
        )
        .where(StockPrice.symbol.in_(normalized_symbols), StockPrice.price_date <= as_of_date)
        .subquery()
    )
    rows = (
        await db.scalars(select(StockPrice).join(ranked, StockPrice.id == ranked.c.id).where(ranked.c.rn == 1))
    ).all()
    return {
        row.symbol: StockPriceFact(
            id=row.id,
            symbol=row.symbol,
            price=row.price,
            currency=row.currency,
            price_date=row.price_date,
            source=row.source,
        )
        for row in rows
    }


async def list_market_data_overrides(
    db: AsyncSession,
    *,
    user_id: UUID,
    as_of_date: date,
    asset_identifiers: Collection[str] | None = None,
    case_insensitive_assets: bool = False,
    future_manual_only: bool = False,
) -> list[MarketDataOverrideFact]:
    """List user-owned market data overrides up to ``as_of_date`` or future manual overrides."""
    if asset_identifiers is not None and not asset_identifiers:
        return []
    filters = [MarketDataOverride.user_id == user_id]
    if future_manual_only:
        filters.append(MarketDataOverride.source == PriceSource.MANUAL)
        filters.append(MarketDataOverride.price_date > as_of_date)
    else:
        filters.append(MarketDataOverride.price_date <= as_of_date)
    if asset_identifiers is not None:
        if case_insensitive_assets:
            normalized = {ident.strip().upper() for ident in asset_identifiers if ident.strip()}
            if not normalized:
                return []
            filters.append(func.upper(MarketDataOverride.asset_identifier).in_(normalized))
        else:
            filters.append(MarketDataOverride.asset_identifier.in_(asset_identifiers))

    rows = (
        await db.scalars(
            select(MarketDataOverride)
            .where(*filters)
            .order_by(MarketDataOverride.price_date.desc(), MarketDataOverride.created_at.desc())
        )
    ).all()
    return [
        MarketDataOverrideFact(
            id=row.id,
            asset_identifier=row.asset_identifier,
            price=row.price,
            currency=row.currency,
            price_date=row.price_date,
            source=row.source,
        )
        for row in rows
    ]


__all__ = [
    "get_latest_synced_stock_price",
    "get_manual_override_price_on_date",
    "list_latest_synced_stock_prices",
    "list_manual_override_prices_on_date",
    "list_market_data_overrides",
]
