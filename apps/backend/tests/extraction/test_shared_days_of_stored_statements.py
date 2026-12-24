"""Statements are compared as they are stored, in every currency of them."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from src.extraction.extension.shared_days import statements_that_disagree
from src.extraction.orm.statement_summary import StatementSummary
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account

pytestmark = pytest.mark.uc("UC-15")


async def _statement(
    db, user_id, account_id, name: str, end: date, dollars: tuple[str, str] | None
) -> StatementSummary:
    """10.00 SGD and 30.00 USD are spent. ``dollars`` are the balances that the file shows in USD."""
    statement = build_statement(user_id, f"hash_{name}", 95)
    statement.account_id, statement.currency = account_id, "SGD"
    statement.period_start, statement.period_end = date(2026, 2, 1), end
    statement.opening_balance, statement.closing_balance = Decimal("1000.00"), Decimal("990.00")
    balances = {"SGD": ("1000.00", "990.00")} | ({"USD": dollars} if dollars else {})
    statement.currency_balances = [
        {"currency": currency, "opening": opening, "closing": closing}
        for currency, (opening, closing) in balances.items()
    ]
    db.add(statement)
    await db.flush()
    for currency, amount in (("SGD", "10.00"), ("USD", "30.00")):
        row = await add_txn(
            db,
            statement,
            txn_date=date(2026, 2, 8),
            description=f"KOPI {name}",
            amount=Decimal(amount),
            direction="OUT",
        )
        row.currency = currency
    await db.flush()
    return statement


@pytest.mark.parametrize(
    ("dollars", "agrees"),
    [(("500.00", "470.00"), True), (("800.00", "770.00"), False), (None, False)],
    ids=["same-balances", "other-balances", "balances-not-read"],
)
async def test_two_statements_agree_only_when_every_currency_of_them_does(
    db, test_user, dollars: tuple[str, str] | None, agrees: bool
) -> None:
    account = await create_statement_account(db, test_user.id, "DBS Multi")
    first = await _statement(db, test_user.id, account.id, "A", date(2026, 2, 28), ("500.00", "470.00"))
    second = await _statement(db, test_user.id, account.id, "B", date(2026, 3, 31), dollars)

    disagree = await statements_that_disagree(db, test_user.id, second.id, [first.id])

    assert disagree == (set() if agrees else {first.id})
