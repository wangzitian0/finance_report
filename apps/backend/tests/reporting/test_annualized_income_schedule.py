from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import AccountType, Direction
from src.platform import ValidationFailedError
from src.pricing import (
    ManualValuationBasis,
    ManualValuationComponentType,
    ManualValuationLiquidityClass,
    PrefetchedFxRates,
    PricingError,
    list_current_manual_valuation_facts,
)
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.pricing.orm.market_data import FxRate
from src.reconciliation.orm.fx_conversion import FxConversion
from src.reporting import generate_annualized_income_schedule
from src.reporting.extension.framework_policy import framework_policy_facts_for_user
from src.reporting.extension.reporting_calc import income_bucket
from tests.reporting._report_fixtures import post_lines, post_pair, seed_accounts, seed_fx_rates


async def test_annualized_schedule_falls_back_to_account_currency_and_skips_restricted(
    db: AsyncSession, test_user
) -> None:
    assert ManualValuationComponentType.restricted_compensation_types() == (
        ManualValuationComponentType.ESOP,
        ManualValuationComponentType.RSU,
        ManualValuationComponentType.STOCK_OPTIONS,
    )
    usd_div, usd_cash = await seed_accounts(
        db, test_user.id, ("Dividend Income", AccountType.INCOME, "USD"), ("USD Cash", AccountType.ASSET, "USD")
    )
    await seed_fx_rates(db, ("USD", "SGD", "1.500000", date(2026, 5, 1)), commit=False)
    await post_lines(
        db,
        test_user.id,
        date(2026, 5, 1),
        "fallback",
        [
            (usd_cash, Direction.DEBIT, "20.00", "", Decimal("1.500000")),
            (usd_div, Direction.CREDIT, "20.00", "", Decimal("1.500000")),
        ],
    )
    db.add_all(
        [
            ManualValuationSnapshot(
                user_id=test_user.id,
                component_type=ManualValuationComponentType.RSU,
                liquidity_class=ManualValuationLiquidityClass.RESTRICTED,
                as_of_date=date(2026, 1, 1),
                value=Decimal("10.00"),
                currency="USD",
                source="MULTI-CCY-RSU",
            ),
            ManualValuationSnapshot(
                user_id=test_user.id,
                component_type=ManualValuationComponentType.RSU,
                liquidity_class=ManualValuationLiquidityClass.RESTRICTED,
                as_of_date=date(2026, 5, 1),
                value=Decimal("25.00"),
                currency="USD",
                source="MULTI-CCY-RSU",
            ),
            ManualValuationSnapshot(
                user_id=test_user.id,
                component_type=ManualValuationComponentType.RSU,
                liquidity_class=ManualValuationLiquidityClass.RESTRICTED,
                as_of_date=date(2026, 5, 10),
                value=Decimal("40.00"),
                currency="SGD",
                source="MULTI-CCY-RSU",
            ),
        ]
    )
    await db.commit()
    sched = await generate_annualized_income_schedule(
        db, test_user.id, as_of_date=None, include_restricted_holdings=False, currency="SGD"
    )
    assert (
        sched.as_of_date,
        sched.income.annualized_dividend,
        sched.income.annualized_total,
        sched.restricted_holdings,
        sched.restricted_fair_value_total,
    ) == (date(2026, 5, 1), Decimal("30.00"), Decimal("30.00"), [], Decimal("0.00"))
    assert [
        (f.source, f.currency, f.value)
        for f in await list_current_manual_valuation_facts(db, test_user.id, as_of_date=date(2026, 5, 20))
    ] == [("MULTI-CCY-RSU", "SGD", Decimal("40.00")), ("MULTI-CCY-RSU", "USD", Decimal("25.00"))]
    pf = await framework_policy_facts_for_user(
        db,
        test_user.id,
        as_of_date=date(2026, 5, 20),
        report_period_start=date(2026, 1, 1),
        report_period_end=date(2026, 5, 20),
    )
    assert {(f.currency, f.amount) for f in pf if f.fact_id.startswith("manual_valuation_snapshot:")} == {
        ("USD", Decimal("25.00")),
        ("SGD", Decimal("40.00")),
    }
    with (
        patch.object(PrefetchedFxRates, "prefetch", new=AsyncMock(side_effect=PricingError("Missing FX rate"))),
        pytest.raises(ValidationFailedError) as exc,
    ):
        await generate_annualized_income_schedule(db, test_user.id, as_of_date=date(2026, 5, 20), currency="JPY")
    assert exc.value.status_code == 400


async def test_annualized_schedule_excludes_fx_reval_internal_transfers_and_derives_readonly_fx(
    db: AsyncSession, test_user
) -> None:
    """Annualized income excludes FX_REVALUATION and matched internal transfers while deriving FX read-only."""
    sgd_bank, usd_bank, gbp_bank, salary, bonus_gbp, transfer_div_in, transfer_out = await seed_accounts(
        db,
        test_user.id,
        ("SGD Bank Ann", AccountType.ASSET, "SGD"),
        ("USD Bank Ann", AccountType.ASSET, "USD"),
        ("GBP Bank Ann", AccountType.ASSET, "GBP"),
        ("Salary Income", AccountType.INCOME, "SGD"),
        ("Annual Bonus", AccountType.INCOME, "GBP"),
        ("Dividend Income", AccountType.INCOME, "USD"),
        ("Transfer Clearing Out", AccountType.EXPENSE, "SGD"),
    )
    # Seed only USD->SGD and GBP->USD so GBP->SGD must be bridged read-only without persisting new FxRate rows.
    await seed_fx_rates(
        db,
        ("USD", "SGD", "1.350000", date(2026, 5, 1)),
        ("GBP", "USD", "1.200000", date(2026, 5, 1)),
        commit=False,
    )
    await post_pair(db, test_user.id, date(2026, 5, 1), "Salary", sgd_bank, salary, "1000.00", currency="SGD")
    await post_pair(
        db,
        test_user.id,
        date(2026, 5, 1),
        "Salary FX Reval",
        sgd_bank,
        salary,
        "999.00",
        currency="SGD",
        source_type=JournalEntrySourceType.FX_REVALUATION,
    )
    await post_pair(
        db,
        test_user.id,
        date(2026, 5, 1),
        "GBP Bonus",
        gbp_bank,
        bonus_gbp,
        "100.00",
        currency="GBP",
        fx_rate=Decimal("1.620000"),
    )
    in_e = await post_pair(
        db,
        test_user.id,
        date(2026, 5, 2),
        "Transfer IN USD",
        usd_bank,
        transfer_div_in,
        "500.00",
        currency="USD",
        fx_rate=Decimal("1.350000"),
    )
    out_e = await post_pair(
        db,
        test_user.id,
        date(2026, 5, 2),
        "Transfer OUT SGD",
        transfer_out,
        sgd_bank,
        "675.00",
        currency="SGD",
    )
    db.add(
        FxConversion(
            user_id=test_user.id,
            from_account_id=sgd_bank.id,
            to_account_id=usd_bank.id,
            amount_from=Decimal("675.00"),
            currency_from="SGD",
            amount_to=Decimal("500.00"),
            currency_to="USD",
            rate=Decimal("1.350000"),
            fee=Decimal("0.00"),
            fee_currency="SGD",
            conversion_date=date(2026, 5, 2),
            from_journal_entry_id=out_e.id,
            to_journal_entry_id=in_e.id,
        )
    )
    await db.commit()
    fx_count_before = await db.scalar(select(func.count(FxRate.id)))
    sched = await generate_annualized_income_schedule(
        db, test_user.id, as_of_date=date(2026, 5, 20), currency="SGD", include_restricted_holdings=False
    )
    fx_count_after = await db.scalar(select(func.count(FxRate.id)))
    assert fx_count_after == fx_count_before
    assert sched.income.annualized_salary == Decimal("1000.00")
    assert sched.income.annualized_bonus == Decimal("162.00")
    assert sched.income.annualized_dividend == Decimal("0.00")
    assert sched.income.annualized_total == Decimal("1162.00")
