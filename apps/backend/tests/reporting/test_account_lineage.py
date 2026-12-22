from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import AccountType, JournalEntryStatus
from src.reporting import ReportError, generate_balance_sheet, generate_income_statement, get_account_lineage
from tests.reporting._report_fixtures import post_pair, seed_accounts


@pytest.mark.uc("UC-48")
async def test_account_lineage_returns_posted_contributing_lines(db: AsyncSession, test_user) -> None:
    cash, income, expense = await seed_accounts(
        db,
        test_user.id,
        ("Checking", AccountType.ASSET),
        ("Salary Income", AccountType.INCOME),
        ("Food", AccountType.EXPENSE),
    )
    posted = await post_pair(db, test_user.id, date(2025, 1, 10), "Salary", cash, income, "1000.00")
    await post_pair(db, test_user.id, date(2025, 1, 20), "Groceries", expense, cash, "250.00")
    await post_pair(
        db,
        test_user.id,
        date(2025, 1, 25),
        "Draft",
        cash,
        income,
        "999.00",
        status=JournalEntryStatus.DRAFT,
        commit=True,
    )

    res = await get_account_lineage(db, test_user.id, cash.id, as_of_date=date(2025, 1, 31), currency="SGD")
    assert (res["account_id"], res["account_name"], res["account_type"], res["currency"], res["total"]) == (
        cash.id,
        "Checking",
        AccountType.ASSET,
        "SGD",
        Decimal("750.00"),
    )
    by_memo = {line["memo"]: line for line in res["lines"]}
    assert set(by_memo) == {"Salary", "Groceries"}
    assert (by_memo["Salary"]["amount"], by_memo["Salary"]["journal_entry_id"], by_memo["Groceries"]["amount"]) == (
        Decimal("1000.00"),
        posted.id,
        Decimal("-250.00"),
    )

    with pytest.raises(ReportError):
        await get_account_lineage(db, test_user.id, uuid4(), as_of_date=date(2025, 1, 31))


async def test_account_lineage_emits_fx_warning_instead_of_1_to_1_on_missing_fx(db: AsyncSession, test_user) -> None:
    """Missing FX rate emits missing_fx_rate_partial_skip instead of converting 1:1 (#2963)."""
    cash_usd, income_usd = await seed_accounts(
        db,
        test_user.id,
        ("USD Bank", AccountType.ASSET, "USD"),
        ("USD Consulting", AccountType.INCOME, "USD"),
    )
    await post_pair(
        db, test_user.id, date(2025, 1, 10), "Consulting USD", cash_usd, income_usd, "500.00", currency="USD"
    )
    res = await get_account_lineage(db, test_user.id, cash_usd.id, as_of_date=date(2025, 1, 31), currency="SGD")
    assert res["total"] == Decimal("0.00")
    assert res["lines"][0]["original_amount"] == Decimal("500.00")
    assert res["lines"][0]["amount"] == Decimal("0.00")
    assert res["fx_warnings"] == [
        {
            "type": "missing_fx_rate_partial_skip",
            "base_currency": "USD",
            "quote_currency": "SGD",
            "rate_date": "2025-01-31",
        }
    ]


async def test_account_lineage_and_income_statement_exclude_fx_revaluation(db: AsyncSession, test_user) -> None:
    """Income statement and account lineage match balance sheet by excluding FX_REVALUATION entries."""
    cash, salary = await seed_accounts(
        db,
        test_user.id,
        ("Reval Cash", AccountType.ASSET),
        ("Salary", AccountType.INCOME),
    )
    await post_pair(db, test_user.id, date(2025, 1, 10), "Base Salary", cash, salary, "1000.00")
    await post_pair(
        db,
        test_user.id,
        date(2025, 1, 31),
        "FX Reval",
        cash,
        salary,
        "250.00",
        source_type=JournalEntrySourceType.FX_REVALUATION,
        commit=True,
    )
    bs = await generate_balance_sheet(db, test_user.id, as_of_date=date(2025, 1, 31), currency="SGD")
    inc = await generate_income_statement(
        db, test_user.id, start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), currency="SGD"
    )
    cash_lineage = await get_account_lineage(db, test_user.id, cash.id, as_of_date=date(2025, 1, 31), currency="SGD")
    salary_lineage = await get_account_lineage(
        db, test_user.id, salary.id, as_of_date=date(2025, 1, 31), currency="SGD"
    )

    assert bs["net_income"] == inc["net_income"] == Decimal("1000.00")
    assert cash_lineage["total"] == Decimal("1000.00")
    assert salary_lineage["total"] == Decimal("1000.00")
    assert [row["memo"] for row in cash_lineage["lines"]] == ["Base Salary"]
    assert [row["memo"] for row in salary_lineage["lines"]] == ["Base Salary"]
