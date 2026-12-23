"""The bounds of the recurring-charge rule. The journey through the API proves the rule on real rows."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from src.reconciliation.base.recurring import Charge, RecurringDeparture, payee_key, recurring_departure

_MONTHLY = ("2026-01-05", "2026-02-05", "2026-03-05")


def _charge(number: int, day: str, amount: str = "10.00") -> Charge:
    return Charge(UUID(int=number), date.fromisoformat(day), Decimal(amount))


@pytest.mark.parametrize(
    ("earlier", "day", "flagged"),
    [
        (_MONTHLY, "2026-04-05", True),
        # 35 days after the last month started, then 36.
        (_MONTHLY, "2026-04-09", True),
        (_MONTHLY, "2026-04-10", False),
        # Two months are not yet a habit.
        (_MONTHLY[1:], "2026-04-05", False),
        # A charge every two months is not monthly.
        (("2025-12-05", "2026-02-05", "2026-04-05"), "2026-05-05", False),
    ],
)
def test_only_an_unbroken_monthly_charge_has_a_usual_price(earlier, day, flagged) -> None:
    history = [_charge(number, when) for number, when in enumerate(earlier, start=1)]

    departure = recurring_departure(_charge(9, day, "12.00"), history)

    assert departure == (RecurringDeparture(Decimal("10.00"), None) if flagged else None)


def test_the_same_or_a_lower_price_is_not_a_departure() -> None:
    history = [_charge(number, when) for number, when in enumerate(_MONTHLY, start=1)]

    assert recurring_departure(_charge(9, "2026-04-05"), history) is None
    assert recurring_departure(_charge(9, "2026-04-05", "8.00"), history) is None


def test_payee_key_drops_case_punctuation_and_reference_numbers() -> None:
    assert payee_key("NETFLIX.COM 0105") == payee_key("netflix com 0405") == "netflix com"
    assert payee_key("20260105") == ""
