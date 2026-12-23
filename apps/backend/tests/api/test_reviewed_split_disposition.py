"""A reviewed split that the ledger must refuse books nothing and leaves the row for review.

A foreign-currency split is accepted with any number of legs. The accepted split, its books and its void are the UC-25 journey in ``tests/integration/test_user_case_journeys.py``.
"""

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account

pytestmark = pytest.mark.asyncio


async def _seed(db: AsyncSession, user_id):
    bank = await create_statement_account(db, user_id, "Split Bank")
    accounts = {
        "loan": Account(user_id=user_id, name="Loan", type=AccountType.LIABILITY, currency="SGD"),
        "interest": Account(user_id=user_id, name="Interest", type=AccountType.EXPENSE, currency="SGD"),
        "closed": Account(user_id=user_id, name="Closed", type=AccountType.EXPENSE, currency="SGD", is_active=False),
        "usd": Account(user_id=user_id, name="USD Fees", type=AccountType.EXPENSE, currency="USD"),
    }
    db.add_all(accounts.values())
    statement = build_statement(user_id, "hash_split_refusals", 88)
    statement.account_id = bank.id
    statement.period_start, statement.period_end = date(2025, 1, 1), date(2025, 1, 31)
    statement.opening_balance, statement.closing_balance = Decimal("5000.00"), Decimal("3000.00")
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 5),
        description="LOAN INSTALMENT",
        amount=Decimal("2000.00"),
        direction="OUT",
    )
    ids = {name: str(account.id) for name, account in accounts.items()}
    ids["bank"] = str(bank.id)
    txn_id, ids["statement"] = txn.id, str(statement.id)
    await db.commit()
    return txn_id, ids


def _leg(account: str, intent: str, amount: str = "1000.00", category: str | None = None) -> dict:
    leg = {"account_id": account, "intent": intent, "amount": amount}
    return leg if category is None else {**leg, "category": category}


PRINCIPAL = ("loan", "loan_principal")
INTEREST = ("interest", "loan_interest", "1000.00", "Mortgage")


@pytest.mark.parametrize(
    "legs,detail",
    [
        ([PRINCIPAL, ("interest", "loan_principal")], "incompatible with the counter-account type"),
        ([PRINCIPAL, ("interest", "loan_interest")], "pnl_category_missing"),
        ([("loan", "loan_principal", "1000.00", "Mortgage"), INTEREST], "Only income, expense"),
        ([("bank", "investment_purchase"), INTEREST], "statement's own account"),
        ([("bank", "transfer"), INTEREST], "transfer_unmatched"),
        ([PRINCIPAL, ("closed", "loan_interest", "1000.00", "Mortgage")], "must be active"),
        ([PRINCIPAL, ("usd", "loan_interest", "1000.00", "Mortgage")], "currency must match"),
        ([PRINCIPAL, ("interest", "income", "1000.00", "Salary")], "incompatible with the counter-account type"),
        ([("loan", "loan_principal", "1200.00"), INTEREST], "add up to 2200.00"),
    ],
    ids=[
        "account-type",
        "no-category",
        "category-on-principal",
        "own-account",
        "transfer",
        "inactive",
        "currency",
        "income-on-expense",
        "over",
    ],
)
async def test_a_bad_split_books_nothing(client: AsyncClient, db, test_user, legs, detail):
    txn_id, ids = await _seed(db, test_user.id)

    response = await client.post(
        f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
        json={"rationale": "Lender letter", "legs": [_leg(ids[leg[0]], *leg[1:]) for leg in legs]},
    )

    assert response.status_code == 400, response.text
    assert detail in response.json()["detail"]
    await db.rollback()
    assert await db.scalar(select(func.count(JournalEntry.id))) == 0
    unmatched = (await client.get(f"/reconciliation/unmatched?statement_id={ids['statement']}")).json()["items"]
    assert [row["id"] for row in unmatched] == [str(txn_id)]


@pytest.mark.parametrize(
    "shape",
    ["both-forms", "neither", "one-leg", "sub-cent"],
)
async def test_a_request_states_one_account_or_at_least_two_legs(client: AsyncClient, db, test_user, shape):
    txn_id, ids = await _seed(db, test_user.id)
    legs = [_leg(ids["loan"], "loan_principal"), _leg(ids["interest"], "loan_interest", category="Mortgage")]
    single = {"intent": "loan_principal", "counter_account_id": ids["loan"]}
    body = {
        "both-forms": {**single, "legs": legs},
        "neither": {},
        "one-leg": {"legs": legs[:1]},
        "sub-cent": {"legs": [{**legs[0], "amount": "999.995"}, {**legs[1], "amount": "1000.005"}]},
    }[shape]

    response = await client.post(
        f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions", json={"rationale": "Lender letter", **body}
    )

    assert response.status_code == 422, response.text


async def test_a_foreign_split_balances_although_each_leg_converts_to_half_a_cent(
    client: AsyncClient, db, test_user
) -> None:
    """USD 1000.04 at 1.5 is SGD 1500.06. Its four legs, each rounded to cents on its own, would add up to 1500.08.

    The ledger tolerates one cent, so it must compare the unrounded conversions.
    """
    # A module-level import of src.pricing is circular when pytest collects this file first.
    from src.pricing.orm.market_data import FxRate

    bank = Account(user_id=test_user.id, name="USD Bank", type=AccountType.ASSET, currency="USD")
    accounts = [
        Account(user_id=test_user.id, name=name, type=kind, currency="USD")
        for name, kind in [
            ("Car Loan", AccountType.LIABILITY),
            ("Study Loan", AccountType.LIABILITY),
            ("Interest", AccountType.EXPENSE),
            ("Fees", AccountType.EXPENSE),
        ]
    ]
    rate = FxRate(
        base_currency="USD", quote_currency="SGD", rate_date=date(2025, 1, 5), rate=Decimal("1.5"), source="test"
    )
    statement = build_statement(test_user.id, "hash_split_usd", 89)
    statement.currency = "USD"
    statement.period_start, statement.period_end = date(2025, 1, 1), date(2025, 1, 31)
    statement.opening_balance, statement.closing_balance = Decimal("5000.00"), Decimal("3999.96")
    db.add_all([bank, *accounts, rate])
    await db.flush()
    statement.account_id = bank.id
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 5),
        description="CONSOLIDATED LOAN DEBIT",
        amount=Decimal("1000.04"),
        direction="OUT",
    )
    txn_id = txn.id
    car, study, interest, fees = (str(account.id) for account in accounts)
    await db.commit()

    response = await client.post(
        f"/reconciliation/unmatched/{txn_id}/reviewed-dispositions",
        json={
            "rationale": "Lender letter",
            "legs": [
                _leg(car, "loan_principal", "100.01"),
                _leg(study, "loan_principal", "200.01"),
                _leg(interest, "loan_interest", "300.01", "Mortgage"),
                _leg(fees, "expense", "400.01", "Bank Fees"),
            ],
        },
    )

    assert response.status_code == 200, response.text
    sheet = (await client.get("/reports/balance-sheet?as_of_date=2025-01-31")).json()
    assert sheet["is_balanced"] is True, sheet
    # 1500.06 left the bank. The sheet rounds each loan line, 150.02 + 300.02, and the expense as one sum,
    # 450.015 + 600.015 = 1050.03. The translation reserve takes the cent between them.
    figures = ("total_assets", "total_liabilities", "net_income", "cta_adjustment")
    assert {name: Decimal(str(sheet.get(name))) for name in figures} == {
        "total_assets": Decimal("-1500.06"),
        "total_liabilities": Decimal("-450.04"),
        "net_income": Decimal("-1050.03"),
        "cta_adjustment": Decimal("0.01"),
    }, sheet
