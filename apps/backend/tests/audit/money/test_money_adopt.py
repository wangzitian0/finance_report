from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from src.audit.money import Currency, CurrencyMismatchError, Money
from src.audit.money.adopt import balance_check
from src.extraction.base.validation import validate_balance_per_currency
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation.extension.fx_transfer import TransferLeg

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("opening", "closing", "net", "currency"),
    [
        (Decimal("100"), Decimal("150"), Decimal("50"), "USD"),
        (Decimal("100"), Decimal("151"), Decimal("50"), "SGD"),
        (Decimal("0"), Decimal("0"), Decimal("0"), "*"),
        (Decimal("10"), Decimal("20"), Decimal("9"), "BTC"),
        (Decimal("10"), Decimal("19"), Decimal("9"), None),
    ],
)
def test_balance_check_is_byte_identical(opening, closing, net, currency) -> None:
    expected_legacy = opening + net
    assert balance_check(opening, closing, net, currency) == (expected_legacy, abs(closing - expected_legacy))
