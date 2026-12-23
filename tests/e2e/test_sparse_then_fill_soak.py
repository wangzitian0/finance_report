"""The 12-month sparse-then-fill soak (finance_report#3488).

The gate runs the four-month window of the same journey (#3479). This one holds the
report totals over a full year: months 1 and 12, then 6, then the other nine; the gap
plug goes 35,000.00 -> 31,500.00 -> 0.00 and the snapshot ends trusted. A scheduled
workflow runs it against Staging (.github/workflows/sparse-soak.yml); it gates nothing.
"""

from __future__ import annotations

import pytest
from playwright.async_api import Page

from tests.e2e.test_sparse_then_fill_journey import SparseWindow, run_sparse_then_fill

SOAK_WINDOW = SparseWindow(total_months=12, middle=6)


@pytest.mark.uc("UC-06", "UC-42", "UC-45")
@pytest.mark.e2e
@pytest.mark.journey
async def test_twelve_month_sparse_statements_converge(
    authenticated_page_unique: Page, record_property
) -> None:
    await run_sparse_then_fill(authenticated_page_unique, record_property, SOAK_WINDOW)
