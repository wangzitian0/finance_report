import time
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from src.reporting import generate_balance_sheet, generate_cash_flow, generate_income_statement
from tests.factories import seed_year_of_journal_entries
from tests.reporting._report_fixtures import count_sql_statements

ENTRY_COUNT = 1000
AMOUNT = Decimal("100.00")
LATENCY_BUDGET_SECONDS = 30.0


async def test_year_scale_reporting_ties_out_within_budget(db: AsyncSession, test_user) -> None:
    await seed_year_of_journal_entries(
        db, test_user.id, first_day=date(2026, 1, 1), entry_count=ENTRY_COUNT, amount=AMOUNT
    )
    p_start, p_end = date(2026, 1, 1), date(2026, 12, 31)
    started = time.perf_counter()
    bs = await generate_balance_sheet(db, test_user.id, as_of_date=p_end, currency="SGD")
    inc = await generate_income_statement(db, test_user.id, start_date=p_start, end_date=p_end, currency="SGD")
    cf = await generate_cash_flow(db, test_user.id, start_date=p_start, end_date=p_end, currency="SGD")
    elapsed = time.perf_counter() - started
    expected_cash = AMOUNT * ENTRY_COUNT
    expected_inc = AMOUNT * (ENTRY_COUNT - ENTRY_COUNT // 5)
    assert (
        inc["total_income"],
        inc["net_income"],
        bs["total_assets"],
        bs["is_balanced"],
        cf["summary"]["ending_cash"],
    ) == (
        expected_inc,
        expected_inc,
        expected_cash,
        True,
        expected_cash,
    )
    assert elapsed < LATENCY_BUDGET_SECONDS
