"""The post-journey check reports each broken invariant, over books that are broken on purpose.

The integration journeys rely on ``journey_violations`` to fail. A check that
stopped seeing a violation would pass them all, so each violation is planted here
through the ORM, past the services that refuse it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from common.testing import journey_books
from sqlalchemy import text

from src.ledger import AccountType, Direction, JournalEntryStatus
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reporting import verify_three_statement_articulation
from tests._support.journey_invariants import journey_violations
from tests.factories import UserFactory


async def _account(db, user_id, name: str, kind: AccountType, **fields) -> Account:
    account = Account(user_id=user_id, name=name, type=kind, currency="SGD", **fields)
    db.add(account)
    await db.flush()
    return account


async def _post(db, user_id, debit: Account, credit: Account, amount: str, *, credited: str | None = None) -> None:
    """Commit a posted entry with the database triggers off, so that even a state they refuse can be planted."""
    await db.execute(text("SET LOCAL session_replication_role = replica"))
    entry = JournalEntry(user_id=user_id, entry_date=date(2026, 3, 1), memo="planted", status=JournalEntryStatus.POSTED)
    entry.lines = [
        JournalLine(account_id=debit.id, direction=Direction.DEBIT, amount=Decimal(amount), currency="SGD"),
        JournalLine(
            account_id=credit.id, direction=Direction.CREDIT, amount=Decimal(credited or amount), currency="SGD"
        ),
    ]
    db.add(entry)
    await db.commit()


def _codes(violations: list[str]) -> set[str]:
    return {violation.split(":", 1)[0] for violation in violations}


async def test_sound_books_break_nothing(db, db_engine, test_user) -> None:
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    salary = await _account(db, test_user.id, "Salary", AccountType.INCOME)
    await _post(db, test_user.id, bank, salary, "100.00")

    assert await journey_violations(db_engine) == []


async def test_a_ledger_with_no_posted_entry_is_a_violation(db, db_engine, test_user) -> None:
    assert _codes(await journey_violations(db_engine)) == {"no_posted_entry"}


async def test_an_entry_whose_debits_differ_from_its_credits_is_a_violation(db, db_engine, test_user) -> None:
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    salary = await _account(db, test_user.id, "Salary", AccountType.INCOME)
    await _post(db, test_user.id, bank, salary, "100.00", credited="90.00")

    violations = await journey_violations(db_engine)

    assert {"entry_balance", "accounting_equation", "articulation"} <= _codes(violations), violations


async def test_a_line_on_another_users_account_is_a_violation(db, db_engine, test_user) -> None:
    other = await UserFactory.create_async(db)
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    foreign = await _account(db, other.id, "Their salary", AccountType.INCOME)
    await _post(db, test_user.id, bank, foreign, "100.00")

    violations = await journey_violations(db_engine)

    assert "line_ownership" in _codes(violations), violations


async def test_money_left_in_processing_is_a_violation(db, db_engine, test_user) -> None:
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    processing = await _account(db, test_user.id, "Processing", AccountType.ASSET, code="1199", is_system=True)
    await _post(db, test_user.id, processing, bank, "25.00")

    violations = await journey_violations(db_engine)

    assert "processing_not_cleared: 25.00 SGD is still in transit" in violations, violations


def _sound_facts() -> dict:
    money = Decimal
    return {
        "balance_sheet_is_balanced": True,
        "balance_sheet_equation_delta": money("0.00"),
        "balance_sheet_net_income": money("10.00"),
        "cumulative_ledger_net_income": money("10.00"),
        "income_statement_net_income": money("10.00"),
        "period_ledger_net_income": money("10.00"),
        "income_statement_line_count": 1,
        "cash_flow_beginning_cash": money("5.00"),
        "cash_flow_ending_cash": money("15.00"),
        "cash_flow_net_cash_flow": money("10.00"),
        "cash_flow_opening_adjustment": money("0"),
        "cash_flow_bridge_reconciles": True,
        "cash_flow_discrepancy": money("0.00"),
        "cash_flow_unclassified_cash": money("0.00"),
        "balance_sheet_total_assets": money("110.00"),
        "balance_sheet_total_liabilities": money("0.00"),
        "balance_sheet_total_equity": money("100.00"),
        "balance_sheet_unrealized_fx": money("0.00"),
        "balance_sheet_net_worth_adjustment": money("0.00"),
        "balance_sheet_cta_adjustment": money("0.00"),
        "missing_fx_pairs": [],
    }


@pytest.mark.parametrize(
    ("broken", "codes"),
    [
        ({}, []),
        ({"balance_sheet_is_balanced": False}, ["balance_sheet_equation_failed"]),
        ({"balance_sheet_total_assets": Decimal("111.00")}, ["balance_sheet_equation_failed"]),
        ({"balance_sheet_equation_delta": Decimal("0.01")}, ["balance_sheet_equation_failed"]),
        ({"cumulative_ledger_net_income": Decimal("9.99")}, ["statement_net_income_mismatch"]),
        ({"period_ledger_net_income": Decimal("9.99")}, ["statement_net_income_mismatch"]),
        ({"cash_flow_ending_cash": Decimal("15.01")}, ["cash_flow_rollforward_failed"]),
        ({"cash_flow_bridge_reconciles": False}, ["cash_flow_bridge_failed"]),
        ({"cash_flow_discrepancy": Decimal("1.00")}, ["cash_flow_bridge_failed"]),
        ({"cash_flow_unclassified_cash": Decimal("-2.00")}, ["cash_flow_bridge_failed"]),
        ({"missing_fx_pairs": ["USD/SGD"]}, ["missing_fx_rates"]),
    ],
)
def test_the_browser_check_judges_the_statements_as_the_product_verifier_does(broken: dict, codes: list[str]) -> None:
    facts = {**_sound_facts(), **broken}
    product = [(f.code, f.delta) for f in verify_three_statement_articulation(**facts).failures]

    assert journey_books.articulation_failures(**facts) == product
    assert [code for code, _ in product] == codes
