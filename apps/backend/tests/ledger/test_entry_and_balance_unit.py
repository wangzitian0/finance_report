from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import uuid4

import pytest

from src.audit.money import Money
from src.ledger import (
    DegenerateEntryError,
    Direction,
    Entry,
    Leg,
    UnbalancedEntryError,
    ValidationError,
    validate_fx_rates,
    validate_journal_balance,
)
from tests.ledger._ledger_helpers import make_line

pytestmark = pytest.mark.no_db
A, B, C = uuid4(), uuid4(), uuid4()


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        ([make_line(Direction.DEBIT, "100.00"), make_line(Direction.CREDIT, "100.00")], None),
        ([make_line(Direction.DEBIT, "100.00", None), make_line(Direction.CREDIT, "100.00", None)], None),
        ([make_line(Direction.DEBIT, "100.02"), make_line(Direction.CREDIT, "100.00")], "not balanced"),
        ([make_line(Direction.DEBIT, "100.00"), make_line(Direction.CREDIT, "99.98")], "not balanced"),
        ([make_line(Direction.DEBIT, "50.00"), make_line(Direction.DEBIT, "50.00")], "not balanced"),
        ([make_line(Direction.CREDIT, "100.00")], "at least 2 lines"),
        ([], "at least 2 lines"),
        (
            [make_line(Direction.DEBIT, "100.00", "USD"), make_line(Direction.CREDIT, "100.00", "SGD")],
            "fx_rate required for currency USD",
        ),
    ],
)
def test_validate_journal_balance_cases(lines, match) -> None:
    if match is None:
        validate_journal_balance(lines)
    else:
        with pytest.raises(ValidationError, match=match):
            validate_journal_balance(lines)
