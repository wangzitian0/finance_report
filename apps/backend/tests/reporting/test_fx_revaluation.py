from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import (
    AccountType,
    Direction,
)
from src.ledger.orm.account import Account
from src.ledger.extension.fx_revaluation import (
    RevaluationError,
    calculate_account_balance_in_currency,
    calculate_unrealized_fx_for_account,
    calculate_unrealized_fx_gains,
    get_foreign_currency_accounts,
)
from src.pricing import PricingError
from tests.reporting._report_fixtures import post_lines, seed_accounts, seed_fx_rates


@pytest.fixture
async def fx_reval_accounts(db: AsyncSession, test_user_id):
    return await seed_accounts(
        db,
        test_user_id,
        ("USD Savings", AccountType.ASSET, "USD", {"code": "ASSET-USD-001"}),
        ("SGD Savings", AccountType.ASSET, "SGD", {"code": "ASSET-SGD-001"}),
        ("Salary Income", AccountType.INCOME, "SGD", {"code": "INCOME-001"}),
        commit=True,
    )


async def test_calculate_unrealized_fx_revaluation_and_reval_entry_isolation(
    db: AsyncSession, test_user_id, fx_reval_accounts
) -> None:
    usd_acc, sgd_acc, _ = fx_reval_accounts
    assert await calculate_unrealized_fx_for_account(db, usd_acc, date(2025, 1, 31), "SGD") is None
    await seed_fx_rates(db, ("USD", "SGD", "1.35", date(2025, 1, 31)))
    await post_lines(
        db,
        test_user_id,
        date(2025, 1, 15),
        "USD deposit",
        [
            (usd_acc, Direction.DEBIT, "1000", "USD", Decimal("1.30")),
            (sgd_acc, Direction.CREDIT, "1300", "SGD", Decimal("1")),
        ],
    )
    await post_lines(
        db,
        test_user_id,
        date(2025, 1, 31),
        "FX Reval",
        [(usd_acc, Direction.DEBIT, "50", "SGD", Decimal("1")), (sgd_acc, Direction.CREDIT, "50", "SGD", Decimal("1"))],
        source_type=JournalEntrySourceType.FX_REVALUATION,
        commit=True,
    )

    gains = await calculate_unrealized_fx_gains(db, test_user_id, date(2025, 1, 31), base_currency="SGD")
    assert (gains.revaluation_date, gains.base_currency, gains.accounts_revalued[0].account_id) == (
        date(2025, 1, 31),
        "SGD",
        usd_acc.id,
    )
    r = await calculate_unrealized_fx_for_account(db, usd_acc, date(2025, 1, 31), "SGD")
    assert (
        r.account_currency,
        r.original_balance,
        r.fx_rate_used,
        r.original_balance_base,
        r.revalued_balance_base,
        r.unrealized_gain_loss,
    ) == ("USD", Decimal("1000"), Decimal("1.35"), Decimal("1300"), Decimal("1350"), Decimal("50"))


async def test_calculate_account_balance_in_currency_asset_zero_and_liability(
    db: AsyncSession, test_user_id, fx_reval_accounts
) -> None:
    usd_acc, sgd_acc, _ = fx_reval_accounts
    assert await calculate_account_balance_in_currency(db, usd_acc) == Decimal("0")
    await post_lines(
        db,
        test_user_id,
        date(2025, 1, 15),
        "Dep",
        [
            (usd_acc, Direction.DEBIT, "500", "USD", Decimal("1.30")),
            (sgd_acc, Direction.CREDIT, "650", "SGD", Decimal("1")),
        ],
        commit=True,
    )
    assert await calculate_account_balance_in_currency(db, usd_acc) == Decimal("500")

    loan, offset = await seed_accounts(
        db, test_user_id, ("Loan USD", AccountType.LIABILITY, "USD"), ("Offset USD", AccountType.ASSET, "USD")
    )
    await post_lines(
        db,
        test_user_id,
        date(2025, 1, 1),
        "Liab",
        [
            (loan, Direction.DEBIT, "200", "USD", Decimal("1")),
            (loan, Direction.CREDIT, "500", "USD", Decimal("1")),
            (offset, Direction.DEBIT, "300", "USD", Decimal("1")),
        ],
        commit=True,
    )
    assert await calculate_account_balance_in_currency(db, loan) == Decimal("300")


async def test_income_statement_includes_average_rate_fallback_warning(db: AsyncSession, test_user) -> None:
    from src.pricing import get_average_rate
    from src.reporting import generate_income_statement
    from tests.reporting._report_fixtures import post_pair

    s_date, e_date = date(2025, 1, 1), date(2025, 1, 31)
    cash, income = await seed_accounts(
        db, test_user.id, ("USD Cash", AccountType.ASSET, "USD"), ("USD Salary", AccountType.INCOME, "USD")
    )
    await seed_fx_rates(db, ("USD", "SGD", "1.50", date(2024, 12, 31)), commit=False)
    await post_pair(
        db,
        test_user.id,
        date(2025, 1, 15),
        "USD salary",
        cash,
        income,
        "100.00",
        currency="USD",
        fx_rate=Decimal("1.50"),
        commit=True,
    )
    assert await get_average_rate(db, "USD", "SGD", s_date, e_date) == Decimal("1.50")
    rep = await generate_income_statement(db, test_user.id, start_date=s_date, end_date=e_date, currency="SGD")
    assert rep["net_income"] == Decimal("150.00") and rep["fx_warnings"] == [
        {
            "type": "average_rate_fallback",
            "base_currency": "USD",
            "quote_currency": "SGD",
            "start_date": "2025-01-01",
            "end_date": "2025-01-31",
        }
    ]
