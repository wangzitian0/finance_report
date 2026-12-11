"""Portfolio allocation service - sector, geography, asset class breakdowns.

Moved from ``services/allocation.py`` (#1643, standard-preserving move): FX
conversion now goes through ``pricing``'s published ``convert_amount``.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import AtomicPositionFact
from src.observability import get_logger
from src.portfolio.base.valuation_calculator import AllocationItem, calculate_allocation_breakdown

logger = get_logger(__name__)


class AllocationBreakdown:
    """Allocation breakdown for a category (sector, geography, or asset class)."""

    def __init__(self, category: str, value: Decimal, percentage: Decimal, count: int):
        self.category = category
        self.value = value
        self.percentage = percentage
        self.count = count

    def to_dict(self) -> dict:
        """Convert to dictionary for API response."""
        return {
            "category": self.category,
            "value": self.value,
            "percentage": self.percentage,
            "count": self.count,
        }


async def _get_active_positions_with_atomics(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date,
    *,
    base_currency: str | None = None,
) -> list[tuple[AtomicPositionFact, Decimal]]:
    """Fetch 3-tier active positions held as of ``as_of_date`` valued in ``base_currency``."""
    from src.portfolio.extension.holdings import list_point_in_time_valued_positions

    valued = await list_point_in_time_valued_positions(
        db,
        user_id,
        as_of_date=as_of_date,
        base_currency=base_currency,
    )
    enriched: list[tuple[AtomicPositionFact, Decimal]] = []
    for item in valued:
        fact = item.fact
        snap = fact.snapshot or AtomicPositionFact(
            id=fact.position.id,
            snapshot_date=as_of_date,
            asset_identifier=fact.position.asset_identifier,
            broker=fact.account_name,
            quantity=fact.quantity.value,
            market_value=item.native_market_value.amount,
            cost_basis=fact.cost_money.amount if fact.cost_money else None,
            unit_cost=None,
            currency=item.native_market_value.currency.code,
            asset_type=None,
            sector=None,
            geography=None,
            source_documents=None,
        )
        enriched.append((snap, item.base_market_value))
    return enriched


def _build_allocation(
    enriched: list[tuple],
    key_fn: Callable[[AtomicPositionFact], str],
) -> list[AllocationBreakdown]:
    """Build allocation breakdowns from enriched position data."""
    items = [AllocationItem(category=key_fn(atomic), value=value_base) for atomic, value_base in enriched]
    breakdown_results = calculate_allocation_breakdown(items)
    return [
        AllocationBreakdown(
            category=r.category,
            value=r.value,
            percentage=r.percentage,
            count=r.count,
        )
        for r in breakdown_results
    ]


def _maybe_slice_allocation(
    items: list[AllocationBreakdown], *, limit: int | None, offset: int
) -> list[AllocationBreakdown]:
    """Apply optional boundary slicing inside the portfolio allocation service."""
    return items if limit is None else items[offset : offset + limit]


async def get_sector_allocation(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date | None = None,
    *,
    base_currency: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[AllocationBreakdown]:
    """
    Calculate sector allocation breakdown.

    Args:
        db: Database session
        user_id: User ID
        as_of_date: Calculate as of this date (default: today)

    Returns:
        list[AllocationBreakdown]: Sector breakdown sorted by value (descending)
    """
    if as_of_date is None:
        as_of_date = date.today()

    enriched = await _get_active_positions_with_atomics(db, user_id, as_of_date, base_currency=base_currency)
    return _maybe_slice_allocation(
        _build_allocation(enriched, lambda a: a.sector or "Unknown"), limit=limit, offset=offset
    )


async def get_geography_allocation(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date | None = None,
    *,
    base_currency: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[AllocationBreakdown]:
    """
    Calculate geography allocation breakdown.

    Args:
        db: Database session
        user_id: User ID
        as_of_date: Calculate as of this date (default: today)

    Returns:
        list[AllocationBreakdown]: Geography breakdown sorted by value (descending)
    """
    if as_of_date is None:
        as_of_date = date.today()

    enriched = await _get_active_positions_with_atomics(db, user_id, as_of_date, base_currency=base_currency)
    return _maybe_slice_allocation(
        _build_allocation(enriched, lambda a: a.geography or "Unknown"), limit=limit, offset=offset
    )


async def get_asset_class_allocation(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date | None = None,
    *,
    base_currency: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[AllocationBreakdown]:
    """
    Calculate asset class allocation breakdown.

    Args:
        db: Database session
        user_id: User ID
        as_of_date: Calculate as of this date (default: today)

    Returns:
        list[AllocationBreakdown]: Asset class breakdown sorted by value (descending)
    """
    if as_of_date is None:
        as_of_date = date.today()

    def _asset_class_key(atomic):
        asset_type = atomic.asset_type
        if not asset_type:
            return "Unknown"
        # Handle both Enum member and string (from tests or DB)
        val = asset_type.value if hasattr(asset_type, "value") else str(asset_type)
        return val.replace("_", " ").title()

    enriched = await _get_active_positions_with_atomics(db, user_id, as_of_date, base_currency=base_currency)
    return _maybe_slice_allocation(_build_allocation(enriched, _asset_class_key), limit=limit, offset=offset)
