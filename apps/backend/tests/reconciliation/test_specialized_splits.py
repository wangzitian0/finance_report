from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.ledger import AccountType, Direction
from src.ledger.splits import SplitLine, calculate_reconciliation_adjustment

pytestmark = pytest.mark.no_db


def test_flow_18_reconciliation_adjustment_threshold_and_zero_split() -> None:
    with pytest.raises(ValueError, match="exceeds immaterial threshold"):
        calculate_reconciliation_adjustment(
            bank_balance=Decimal("1000.00"), book_balance=Decimal("1000.10"), threshold=Decimal("0.05")
        )
    with pytest.raises(ValidationError):
        SplitLine(role="zero_plug", account_kind=AccountType.ASSET, direction=Direction.DEBIT, amount=Decimal("0.00"))
