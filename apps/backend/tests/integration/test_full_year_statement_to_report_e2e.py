"""Twelve bank files, one per month, give the reports of the year."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient

from tests.integration.test_core_journeys_books import _flows, _post
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import _account, _bank_csv, _cash_sections, _get, _money

pytestmark = pytest.mark.integration


async def test_full_year_statement_to_report_ties_out(client: AsyncClient, model_names_rows) -> None:
    """Each month 5000.00 come in and 1500.00 go out, so the year leaves 42000.00."""
    model_names_rows({"Salary": "SALARY", "Rent": "HOUSING"})
    account = await _account(client, "DBS Cash", "ASSET")
    for month in range(1, 13):
        rows = [(f"2026-{month:02d}-05", "Salary", "", "5000.00"), (f"2026-{month:02d}-20", "Rent", "1500.00", "")]
        opening, closing = 3500 * (month - 1), 3500 * month
        content = _bank_csv(f"2026-{month:02d}-01", f"2026-{month:02d}-28", f"{opening}.00", f"{closing}.00", rows)
        await _post(client, f"{month}.csv", content, "DBS", account)

    assert await _flows(client) == _money("60000.00", "18000.00", "42000.00")
    assert await _cash_sections(client, "2026-01-01", "2026-12-31") == _money("42000.00", "0.00", "0.00")
    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-12-31")
    assert (Decimal(sheet["total_assets"]), Decimal(sheet["equation_delta"]), sheet["is_balanced"]) == (
        Decimal("42000.00"),
        Decimal("0.00"),
        True,
    )
