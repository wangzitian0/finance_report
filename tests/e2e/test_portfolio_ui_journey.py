from __future__ import annotations

from datetime import date, timedelta

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url, setup_runner_page


@pytest.mark.uc("UC-35")
@pytest.mark.e2e
async def test_portfolio_trade_price_override_holdings_and_schedule(page: Page) -> None:
    """Compact core_e2e proof: /portfolio?panel=trade -> ?panel=prices -> HoldingsTable & InvestmentPerformanceSchedule."""
    await setup_runner_page(page, "portfolio_ui", (("Brokerage Cash", "ASSET"),))

    trade_date = (date.today() - timedelta(days=10)).isoformat()
    await page.goto(get_url("/portfolio?panel=trade"), wait_until="domcontentloaded")
    assert "/login" not in page.url

    trade_dialog = page.get_by_role("dialog", name="Record trade", exact=True)
    await expect(trade_dialog).to_be_visible(timeout=15000)
    await trade_dialog.get_by_label("Trade side").select_option("BUY")
    await trade_dialog.get_by_label("Trade date").fill(trade_date)
    await trade_dialog.get_by_label("Ticker").fill("AAPL")
    await trade_dialog.get_by_label("Trade currency").fill("SGD")
    await trade_dialog.get_by_label("Quantity").fill("10")
    await trade_dialog.get_by_label("Unit price").fill("100.00")
    await trade_dialog.get_by_label("Fees").fill("0.00")

    async with page.expect_response(
        lambda r: "/api/portfolio/trades" in r.url and r.request.method == "POST"
    ) as trade_resp_info:
        await trade_dialog.get_by_role("button", name="Submit trade", exact=True).click()
    assert (await trade_resp_info.value).status in (200, 201)
    await expect(trade_dialog).not_to_be_visible(timeout=15000)
    await expect(page.get_by_role("link", name="AAPL", exact=True)).to_be_visible(timeout=15000)

    await page.goto(get_url("/portfolio?panel=prices"), wait_until="domcontentloaded")
    prices_dialog = page.get_by_role("dialog", name="Update Market Prices", exact=True)
    await expect(prices_dialog).to_be_visible(timeout=15000)
    ticker_select = prices_dialog.locator("select")
    if await ticker_select.count() > 0:
        await ticker_select.first.select_option("AAPL")
    else:
        await prices_dialog.get_by_placeholder("AAPL, MSFT...").fill("AAPL")
    await prices_dialog.locator('input[type="number"]').fill("120.00")
    await prices_dialog.locator('input[maxlength="3"]').fill("SGD")
    await prices_dialog.locator('input[type="date"]').fill(date.today().isoformat())

    async with page.expect_response(
        lambda r: "/api/pricing/price-overrides" in r.url and r.request.method == "POST"
    ) as price_resp_info:
        await prices_dialog.get_by_role("button", name="Update Prices", exact=True).click()
    assert (await price_resp_info.value).status in (200, 201)
    await expect(prices_dialog).not_to_be_visible(timeout=15000)

    await expect(page.get_by_test_id("total-portfolio-value")).to_contain_text("1,200", timeout=15000)
    await expect(page.locator("table").filter(has_text="AAPL")).to_contain_text("1,200")

    schedule = page.locator("section").filter(
        has=page.get_by_role("heading", name="Investment Performance Report Schedule", exact=True)
    )
    await expect(schedule).to_be_visible(timeout=15000)
    await expect(schedule).to_contain_text("AAPL")
    await expect(schedule).to_contain_text("XIRR")
