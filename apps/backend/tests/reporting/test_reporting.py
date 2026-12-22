from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import AccountType
from src.pricing import ManualValuationComponentType, ManualValuationLiquidityClass, PrefetchedFxRates
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.pricing.orm.market_data import FxRate
from src.reporting import (
    ReportError,
    generate_balance_sheet,
    generate_cash_flow,
    generate_income_statement,
    get_category_breakdown,
)
from src.reporting.extension.reporting_calc import MAX_TREND_POINTS, _iter_periods
from tests.reporting._report_fixtures import build_standard_chart_of_accounts, make_pair_entry


@pytest.fixture
async def chart_of_accounts(db: AsyncSession, test_user_id):
    return await build_standard_chart_of_accounts(db, test_user_id)


@pytest.mark.uc("UC-42")
async def test_reporting_dashboard_fixture_exact_totals(db: AsyncSession, chart_of_accounts, test_user_id) -> None:
    cash, liability, equity, income, expense = chart_of_accounts
    db.add_all(
        [
            make_pair_entry(test_user_id, date(2025, 1, 1), "Owner", cash, equity, "1000.00"),
            make_pair_entry(test_user_id, date(2025, 1, 10), "Salary", cash, income, "500.00"),
            make_pair_entry(test_user_id, date(2025, 1, 15), "Rent", expense, cash, "200.00"),
            make_pair_entry(test_user_id, date(2025, 1, 20), "Card", cash, liability, "300.00"),
        ]
    )
    await db.commit()
    bs = await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 1, 31), currency="SGD")
    inc = await generate_income_statement(
        db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), currency="SGD"
    )
    cf = await generate_cash_flow(
        db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), currency="SGD"
    )
    assert (
        bs["total_assets"],
        bs["total_liabilities"],
        bs["total_equity"],
        bs["net_income"],
        bs["unrealized_fx_gain_loss"],
        bs["net_worth_adjustment_gain_loss"],
        bs["equation_delta"],
        bs["is_balanced"],
    ) == (
        Decimal("1600.00"),
        Decimal("300.00"),
        Decimal("1000.00"),
        Decimal("300.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        True,
    )
    assert bs["assets"] == [
        {
            "account_id": cash.id,
            "name": "Cash",
            "type": AccountType.ASSET,
            "parent_id": None,
            "amount": Decimal("1600.00"),
            "provenance": "manual",
            "source_currency": "SGD",
            "native_amount": Decimal("1600.00"),
            "allocation_asset_class": "cash",
            "allocation_liquidity_class": "liquid",
            "allocation_source_type": "ledger_account",
        }
    ]
    assert bs["liabilities"] == [
        {
            "account_id": liability.id,
            "name": "Credit Card",
            "type": AccountType.LIABILITY,
            "parent_id": None,
            "amount": Decimal("300.00"),
            "provenance": "manual",
            "source_currency": "SGD",
            "native_amount": Decimal("300.00"),
            "allocation_asset_class": "liability",
            "allocation_liquidity_class": "liability",
            "allocation_source_type": "ledger_account",
        }
    ]
    assert any(w.get("type") == "missing_opening_balance" for w in bs["opening_balance_warnings"])
    assert (
        inc["total_income"],
        inc["total_expenses"],
        inc["net_income"],
        inc["unrealized_fx_gain_loss"],
        inc["comprehensive_income"],
    ) == (Decimal("500.00"), Decimal("200.00"), Decimal("300.00"), Decimal("0.00"), Decimal("300.00"))
    assert inc["trends"] == [
        {
            "period_start": date(2025, 1, 1),
            "period_end": date(2025, 1, 31),
            "total_income": Decimal("500.00"),
            "total_expenses": Decimal("200.00"),
            "net_income": Decimal("300.00"),
        }
    ]
    assert cf["operating"] == [
        {
            "category": "Operating",
            "subcategory": "Salary",
            "amount": Decimal("500.00"),
            "description": "Inflow - Salary",
            "account_id": income.id,
        },
        {
            "category": "Operating",
            "subcategory": "Dining",
            "amount": Decimal("-200.00"),
            "description": "Outflow - Dining",
            "account_id": expense.id,
        },
    ]
    assert (
        cf["investing"] == cf["financing"] == []
        and cf["proof_state"] == "unproven"
        and cf["cash_bridge"]["unclassified_cash"] == Decimal("1300.00")
    )
    assert cf["summary"] == {
        "operating_activities": Decimal("300.00"),
        "investing_activities": Decimal("0.00"),
        "financing_activities": Decimal("0.00"),
        "net_cash_flow": Decimal("1600.00"),
        "beginning_cash": Decimal("0.00"),
        "ending_cash": Decimal("1600.00"),
    }
