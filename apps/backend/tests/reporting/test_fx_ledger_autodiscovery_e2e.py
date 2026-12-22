from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import AccountType
from src.reconciliation.orm.fx_conversion import FxConversion
from src.reporting import generate_balance_sheet, generate_income_statement
from tests.reporting._report_fixtures import post_pair, seed_accounts, seed_fx_rates

_OUT_SGD = Decimal("1360.00")
_IN_USD = Decimal("1000.00")
_RATE = Decimal("1.360000")
_REPORT_DATE = date(2025, 6, 30)
_PERIOD_START = date(2025, 6, 1)
_TXN_DATE = date(2025, 6, 15)


async def test_same_day_round_trip_nets_zero_pnl_through_live_report(db: AsyncSession, test_user) -> None:
    await seed_fx_rates(
        db,
        ("USD", "SGD", _RATE, _TXN_DATE),
        ("SGD", "USD", (Decimal("1") / _RATE).quantize(Decimal("0.000001")), _TXN_DATE),
        commit=False,
    )
    sgd_b, usd_b, in_u, out_s, in_s, out_u = await seed_accounts(
        db,
        test_user.id,
        ("SGD Bank", AccountType.ASSET, "SGD"),
        ("USD Bank", AccountType.ASSET, "USD"),
        ("Transfer In USD", AccountType.INCOME, "USD"),
        ("Transfer Out SGD", AccountType.EXPENSE, "SGD"),
        ("Transfer In SGD", AccountType.INCOME, "SGD"),
        ("Transfer Out USD", AccountType.EXPENSE, "USD"),
    )
    await post_pair(db, test_user.id, _TXN_DATE, "1", out_s, sgd_b, _OUT_SGD, currency="SGD")
    await post_pair(db, test_user.id, _TXN_DATE, "2", usd_b, in_u, _IN_USD, currency="USD", fx_rate=_RATE)
    await post_pair(db, test_user.id, _TXN_DATE, "3", out_u, usd_b, _IN_USD, currency="USD", fx_rate=_RATE)
    await post_pair(db, test_user.id, _TXN_DATE, "4", sgd_b, in_s, _OUT_SGD, currency="SGD", commit=True)
    rep = await generate_income_statement(
        db, test_user.id, start_date=_PERIOD_START, end_date=_REPORT_DATE, currency="SGD"
    )
    assert (rep["total_income"], rep["total_expenses"], rep["net_income"]) == (
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
    )
