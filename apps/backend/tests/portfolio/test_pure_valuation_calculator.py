from decimal import Decimal

import pytest

from src.portfolio.base.valuation_calculator import (
    AllocationBreakdownResult,
    AllocationItem,
    calculate_allocation_breakdown,
)

pytestmark = pytest.mark.no_db


@pytest.mark.uc("UC-38")
def test_allocation_breakdown_aggregates_sorts_and_handles_empty() -> None:
    empty = calculate_allocation_breakdown([])
    breakdown = calculate_allocation_breakdown(
        [
            AllocationItem(category="Technology", value=Decimal("6000.00")),
            AllocationItem(category="Finance", value=Decimal("3000.00")),
            AllocationItem(category="Technology", value=Decimal("4000.00")),
            AllocationItem(category="Healthcare", value=Decimal("7000.00")),
            AllocationItem(category="", value=Decimal("0.00")),
        ]
    )
    assert empty == []
    assert all(isinstance(item, AllocationBreakdownResult) for item in breakdown)
    assert [(b.category, b.value, b.percentage, b.count) for b in breakdown] == [
        ("Technology", Decimal("10000.00"), Decimal("50.00"), 2),
        ("Healthcare", Decimal("7000.00"), Decimal("35.00"), 1),
        ("Finance", Decimal("3000.00"), Decimal("15.00"), 1),
        ("Unknown", Decimal("0.00"), Decimal("0.00"), 1),
    ]
    assert sum(b.percentage for b in breakdown) == Decimal("100.00")

    zero_total = calculate_allocation_breakdown([AllocationItem(category="Cash", value=Decimal("0.00"))])
    assert zero_total == [AllocationBreakdownResult("Cash", Decimal("0.00"), Decimal("0.00"), 1)]
