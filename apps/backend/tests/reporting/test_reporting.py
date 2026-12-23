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


async def test_balance_sheet_equation_and_provenance(db: AsyncSession, chart_of_accounts, test_user_id) -> None:
    cash, _liab, equity, income, expense = chart_of_accounts
    mv = ManualValuationSnapshot(
        user_id=test_user_id,
        component_type=ManualValuationComponentType.PROPERTY_VALUE,
        liquidity_class=ManualValuationLiquidityClass.ILLIQUID,
        as_of_date=date(2026, 1, 31),
        value=Decimal("900000.00"),
        currency="SGD",
        source="manual appraisal",
    )
    db.add_all(
        [
            make_pair_entry(
                test_user_id,
                date(2026, 1, 1),
                "Owner",
                cash,
                equity,
                "1000.00",
                source_type=JournalEntrySourceType.MANUAL,
            ),
            make_pair_entry(
                test_user_id,
                date(2026, 1, 15),
                "Salary",
                cash,
                income,
                "5000.00",
                source_type=JournalEntrySourceType.AUTO_PARSED,
            ),
            make_pair_entry(
                test_user_id,
                date(2026, 1, 20),
                "Fee",
                expense,
                cash,
                "120.00",
                source_type=JournalEntrySourceType.SYSTEM,
            ),
            mv,
        ]
    )
    await db.commit()
    bs = await generate_balance_sheet(db, test_user_id, as_of_date=date(2026, 1, 31), currency="SGD")
    inc = await generate_income_statement(
        db, test_user_id, start_date=date(2026, 1, 1), end_date=date(2026, 1, 31), currency="SGD"
    )
    assert (
        bs["total_assets"],
        bs["total_liabilities"],
        bs["total_equity"],
        bs["equation_delta"],
        bs["is_balanced"],
    ) == (Decimal("905880.00"), Decimal("0.00"), Decimal("1000.00"), Decimal("0.00"), True)
    assert (inc["total_income"], inc["total_expenses"], inc["net_income"]) == (
        Decimal("5000.00"),
        Decimal("120.00"),
        Decimal("4880.00"),
    )
    asset_by_name = {line["name"]: line for line in bs["assets"]}
    assert (
        asset_by_name["Cash"]["provenance"],
        asset_by_name["Valuation: manual appraisal (property value)"]["provenance"],
    ) == ("derived", "manual")
    assert (inc["income"][0]["provenance"], inc["expenses"][0]["provenance"]) == ("imported", "derived")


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


@pytest.mark.parametrize(
    ("fn_name", "kwargs", "match"),
    [
        (
            "generate_income_statement",
            {"start_date": date(2025, 2, 1), "end_date": date(2025, 1, 1), "currency": "SGD"},
            "start_date must be before end_date",
        ),
        (
            "get_category_breakdown",
            {"breakdown_type": AccountType.ASSET, "period": "monthly", "currency": "SGD"},
            "Breakdown type must be income or expense",
        ),
        (
            "get_category_breakdown",
            {"breakdown_type": AccountType.INCOME, "period": "weekly", "currency": "SGD"},
            "Unsupported period",
        ),
        (
            "generate_cash_flow",
            {"start_date": date(2025, 2, 1), "end_date": date(2025, 1, 1), "currency": "SGD"},
            "start_date must be before end_date",
        ),
    ],
)
async def test_reporting_validation_errors(
    db: AsyncSession, chart_of_accounts, test_user_id, fn_name: str, kwargs: dict, match: str
) -> None:
    fn = globals()[fn_name]
    with pytest.raises(ReportError, match=match):
        await fn(db, test_user_id, **kwargs)


async def test_balance_sheet_fx_error_partial_skip(db: AsyncSession, chart_of_accounts, test_user_id) -> None:
    db.add(
        make_pair_entry(
            test_user_id,
            date.today(),
            "FX entry",
            chart_of_accounts[0],
            chart_of_accounts[2],
            "100.00",
            currency="USD",
            fx_rate=Decimal("1.00"),
        )
    )
    await db.commit()
    rep = await generate_balance_sheet(db, test_user_id, as_of_date=date.today(), currency="SGD")
    assert rep["total_assets"] == Decimal("0.00") and any(
        w["type"] == "missing_fx_rate_partial_skip" for w in rep["fx_warnings"]
    )


async def test_income_statement_filters_and_fallback_rate(
    db: AsyncSession, chart_of_accounts, test_user_id, monkeypatch
) -> None:
    cash, _l, _e, income, expense = chart_of_accounts
    db.add_all(
        [
            make_pair_entry(
                test_user_id, date(2025, 1, 15), "Tagged", cash, income, "3000.00", tags={"business": True}
            ),
            make_pair_entry(test_user_id, date(2025, 1, 16), "Personal", cash, income, "2000.00"),
            make_pair_entry(test_user_id, date(2025, 1, 17), "Exp", expense, cash, "1500.00"),
        ]
    )
    await db.commit()
    assert (
        await generate_income_statement(
            db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), currency="SGD", tags=["business"]
        )
    )["total_income"] == Decimal("3000.00")
    assert (
        await generate_income_statement(
            db,
            test_user_id,
            start_date=date(2025, 1, 1),
            end_date=date(2025, 1, 31),
            currency="SGD",
            tags=["business"],
            account_type=AccountType.INCOME,
        )
    )["total_income"] == Decimal("3000.00")
    exp_only = await generate_income_statement(
        db,
        test_user_id,
        start_date=date(2025, 1, 1),
        end_date=date(2025, 1, 31),
        currency="SGD",
        account_type=AccountType.EXPENSE,
    )
    assert (exp_only["total_income"], exp_only["total_expenses"], exp_only["income"]) == (
        Decimal("0.00"),
        Decimal("1500.00"),
        [],
    )

    db.add(
        FxRate(
            base_currency="USD", quote_currency="SGD", rate=Decimal("1.35"), rate_date=date(2025, 1, 31), source="test"
        )
    )
    db.add(
        make_pair_entry(
            test_user_id, date(2025, 1, 15), "USD", cash, income, "100.00", currency="USD", fx_rate=Decimal("1.35")
        )
    )
    await db.commit()
    monkeypatch.setattr(PrefetchedFxRates, "get_rate", lambda self, *a, **kw: None)
    rep = await generate_income_statement(
        db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), currency="SGD"
    )
    assert rep["total_income"] == Decimal("5135.00")
