"""Which outflows are a monthly recurring charge, and how a new charge departs from it.

A charge repeats when the three months before it each hold one for the same payee, about a month apart, at a price
that came back at least once. Bills that differ every time are not flagged.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.reconciliation.base.scoring_engine import normalize_text

# A charge this soon after the first charge of a month belongs to that month.
MIN_MONTH_DAYS = 25
MAX_MONTH_DAYS = 35
MONTHS_THAT_PROVE = 3
# Enough history for three months and the current one, each at its longest.
HISTORY_DAYS = 150


@dataclass(frozen=True, slots=True)
class Charge:
    """One outflow of one payee."""

    id: UUID
    txn_date: date
    amount: Decimal


@dataclass(frozen=True, slots=True)
class RecurringDeparture:
    """How a charge differs from the recurring charge it follows."""

    usual_amount: Decimal | None
    """The highest price of the three months, when the charge is above it."""
    same_month_date: date | None
    """The day of the first charge of this month, when the charge is a further one."""


def payee_key(description: str | None) -> str:
    """The description without punctuation, case and the numbers that change from one charge to the next."""
    return " ".join(word for word in normalize_text(description).split() if not word.isdigit())


def recurring_departure(charge: Charge, history: Iterable[Charge]) -> RecurringDeparture | None:
    """Compare ``charge`` with the earlier charges of its payee. ``None`` when nothing departs."""
    earlier = sorted(
        (
            other
            for other in history
            if (other.txn_date, other.id) < (charge.txn_date, charge.id)
            and (charge.txn_date - other.txn_date).days <= HISTORY_DAYS
        ),
        key=lambda other: (other.txn_date, other.id),
    )
    months: list[list[Charge]] = []
    for other in earlier:
        if months and (other.txn_date - months[-1][0].txn_date).days < MIN_MONTH_DAYS:
            months[-1].append(other)
        else:
            months.append([other])

    months = months[-MONTHS_THAT_PROVE:]
    if len(months) < MONTHS_THAT_PROVE:
        return None
    firsts = [month[0] for month in months]
    days_since = (charge.txn_date - firsts[-1].txn_date).days
    gaps = [(late.txn_date - soon.txn_date).days for soon, late in zip(firsts, firsts[1:], strict=False)]
    # One doubled month does not end a subscription; two mean that the payee is paid more often than monthly.
    if (
        max(*gaps, days_since) > MAX_MONTH_DAYS
        or sum(len(month) > 1 for month in months) > 1
        or len({first.amount for first in firsts}) == MONTHS_THAT_PROVE
    ):
        return None

    highest = max(first.amount for first in firsts)
    departure = RecurringDeparture(
        usual_amount=highest if charge.amount > highest else None,
        same_month_date=firsts[-1].txn_date if days_since < MIN_MONTH_DAYS else None,
    )
    return departure if departure != RecurringDeparture(None, None) else None
