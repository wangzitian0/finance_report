from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.audit import JournalEntrySourceType
from src.ledger import AccountType, Direction
from src.portfolio import InvestmentAccountingService, InvestmentAccountingValidationError
from src.reporting.extension.reporting_calc import _provenance_from_source_type, _quantize_money, income_bucket
from src.schemas import AccountCreate, AccountUpdate, JournalEntryCreate, JournalLineCreate, VoidJournalEntryRequest

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("amount", "expected"),
    [("123.45", Decimal("123.45")), ("1.50E+2", Decimal("150.00")), (Decimal("100.50"), Decimal("100.50"))],
)
def test_journal_line_decimal_parsing(amount, expected) -> None:
    line = JournalLineCreate(account_id=uuid4(), direction=Direction.DEBIT, amount=amount, currency="SGD")
    assert line.amount == expected and isinstance(line.amount, Decimal)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Monthly Salary", "salary"),
        ("Annual Bonus", "bonus"),
        ("Dividend payout", "dividend"),
        ("grocery refund", None),
    ],
)
def test_income_bucket_and_quantize_money(text, expected) -> None:
    assert income_bucket(text) == expected
    assert _quantize_money(5) == Decimal("5.00")
    assert _quantize_money(Decimal("1.005")) == Decimal("1.00")
