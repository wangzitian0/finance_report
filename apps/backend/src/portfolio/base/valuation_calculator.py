"""AC-portfolio.valuation.1: Pure domain calculation core for portfolio valuation & asset allocation.

Zero-DB, zero-mock, pure Python Decimal mathematical reductions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from src.audit.money import to_money
from src.audit.ratio import Ratio


@dataclass(frozen=True)
class AllocationItem:
    """Generic category value pair for portfolio breakdowns."""

    category: str
    value: Decimal


@dataclass(frozen=True)
class AllocationBreakdownResult:
    """Calculated allocation share for a single category."""

    category: str
    value: Decimal
    percentage: Decimal
    count: int


def calculate_allocation_breakdown(
    items: Sequence[AllocationItem],
) -> list[AllocationBreakdownResult]:
    """Group items by category, calculate percentage of total value, and sort descending."""
    category_values: dict[str, Decimal] = {}
    category_counts: dict[str, int] = {}
    total_value = Decimal("0.00")

    for item in items:
        cat = item.category or "Unknown"
        category_values[cat] = category_values.get(cat, Decimal("0.00")) + item.value
        category_counts[cat] = category_counts.get(cat, 0) + 1
        total_value += item.value

    results = []
    for cat, val in category_values.items():
        ratio = Ratio.fraction_or_zero(val, total_value)
        results.append(
            AllocationBreakdownResult(
                category=cat,
                value=to_money(val),
                percentage=ratio.to_percent(),
                count=category_counts[cat],
            )
        )

    results.sort(key=lambda x: x.value, reverse=True)
    return results
