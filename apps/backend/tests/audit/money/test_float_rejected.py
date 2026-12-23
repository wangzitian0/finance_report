"""The red line of the numeric value types: a ``float`` never becomes an amount."""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.audit.money.errors import FloatNotAllowedError as MoneyFloatError
from src.audit.money.exchange_rate import ExchangeRate
from src.audit.money.money import Money
from src.audit.quantity.errors import FloatNotAllowedError as QuantityFloatError
from src.audit.quantity.quantity import Quantity
from src.audit.ratio.errors import FloatNotAllowedError as RatioFloatError
from src.audit.ratio.ratio import Ratio

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("build", "error"),
    [
        pytest.param(lambda: Money(0.1, "SGD"), MoneyFloatError, id="money"),
        pytest.param(lambda: Money(Decimal("1.00"), "SGD") * 0.1, MoneyFloatError, id="money-times-float"),
        pytest.param(lambda: Ratio(0.1), RatioFloatError, id="ratio"),
        pytest.param(lambda: Ratio.fraction(0.1, 1), RatioFloatError, id="ratio-part"),
        pytest.param(lambda: Quantity(0.1, "shares"), QuantityFloatError, id="quantity"),
        pytest.param(lambda: ExchangeRate("USD", "SGD", 1.3), MoneyFloatError, id="exchange-rate"),
    ],
)
def test_a_float_is_refused(build, error) -> None:
    with pytest.raises(error):
        build()
