"""Portfolio allocation service - sector, geography, asset class breakdowns.

Moved from ``services/allocation.py`` (#1643, standard-preserving move): FX
conversion now goes through ``pricing``'s published ``convert_amount``.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import AtomicPositionFact
from src.portfolio.orm.portfolio import ManagedPosition
from src.ledger import account_name_scalar_subquery, owned_account_ids_subquery
from src.observability import get_logger
from src.platform import require_base_currency
from src.portfolio.base.valuation_calculator import AllocationItem, calculate_allocation_breakdown
from src.portfolio.extension.performance import batch_latest_atomic_positions
from src.pricing import convert_amount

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
    """
    Fetch positions held as of as_of_date and their latest atomic snapshots in batch.

    Returns list of (AtomicPosition, value_in_base_currency) tuples for positions
    that have atomic data. Point-in-time (#1791 follow-up): as_of_date may be a
    historical date (callers default to today but may pass an explicit one), so
    inclusion is decided by each position's own snapshot quantity on that date,
    not by ManagedPosition.status which reflects today. Positions are keyed by
    (asset_identifier, broker), not asset_identifier alone -- the same ticker
    held at two different brokers must not collapse into one.
    """
    query = select(
        ManagedPosition.asset_identifier,
        account_name_scalar_subquery(ManagedPosition.account_id, user_id=user_id),
    ).where(
        ManagedPosition.user_id == user_id,
        ManagedPosition.account_id.in_(owned_account_ids_subquery(user_id)),
    )
    result = await db.execute(query)
    position_keys = result.all()
    asset_ids = [identifier for identifier, _broker in position_keys]

    atomic_map = await batch_latest_atomic_positions(db, user_id, asset_ids, as_of_date)
    resolved_base_currency = require_base_currency(base_currency)

    enriched = []
    for identifier, broker in position_keys:
        atomic = atomic_map.get((identifier, broker))
        if atomic is None or atomic.quantity == Decimal("0"):
            continue
        value_base = await convert_amount(
            db,
            atomic.market_value or Decimal("0"),
            atomic.currency,
            resolved_base_currency,
            as_of_date,
        )
        enriched.append((atomic, value_base))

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
