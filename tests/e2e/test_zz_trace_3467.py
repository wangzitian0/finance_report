from __future__ import annotations

from datetime import date, timedelta

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url, setup_runner_page


@pytest.mark.e2e
async def test_trace_3467(page: Page) -> None:
    """Compact core_e2e proof: /portfolio?panel=trade -> ?panel=prices -> HoldingsTable & InvestmentPerformanceSchedule."""
    await setup_runner_page(page, "portfolio_ui", (("Brokerage Cash", "ASSET"),))

    import json as _json, time as _time
    t0 = _time.monotonic()
    def _stamp():
        return round(_time.monotonic() - t0, 3)
    watched = ("/api/portfolio/holdings", "/api/pricing/price-overrides", "/api/portfolio/summary", "/api/reports/net-worth")
    def _on_request(req):
        if any(w in req.url for w in watched):
            print("TRACE", _json.dumps({"t": _stamp(), "ev": "request", "m": req.method, "u": req.url.split("zitian.party")[-1]}), flush=True)
    async def _on_response(resp):
        if any(w in resp.url for w in watched):
            info = {"t": _stamp(), "ev": "response", "m": resp.request.method, "s": resp.status, "u": resp.url.split("zitian.party")[-1]}
            if "/api/portfolio/holdings" in resp.url:
                try:
                    info["mv"] = [i.get("market_value") for i in (await resp.json()).get("items", [])]
                except Exception as exc:  # noqa: BLE001
                    info["err"] = str(exc)[:80]
            print("TRACE", _json.dumps(info), flush=True)
    page.on("request", _on_request)
    page.on("response", lambda r: page.context.loop if False else __import__("asyncio").ensure_future(_on_response(r)))
    page.on("framenavigated", lambda f: print("TRACE", _json.dumps({"t": _stamp(), "ev": "nav", "u": f.url.split("zitian.party")[-1]}), flush=True) if f == page.main_frame else None)
    page.on("console", lambda m: print("TRACE", _json.dumps({"t": _stamp(), "ev": "console", "k": m.type, "x": m.text[:160]}), flush=True) if m.type in ("error", "warning") else None)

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

    import asyncio as _asyncio, os as _os
    _delay = float(_os.getenv("HOLDINGS_DELAY_S", "0"))
    _state = {"armed": _delay > 0}
    async def _slow_first_holdings(route):
        if _state["armed"] and route.request.method == "GET":
            _state["armed"] = False
            real = await route.fetch()          # the server answers now, with the pre-override data
            print("TRACE", _json.dumps({"t": _stamp(), "ev": "held", "delay": _delay}), flush=True)
            await _asyncio.sleep(_delay)        # but the page gets the answer late
            await route.fulfill(response=real)
        else:
            await route.continue_()
    await page.route("**/api/portfolio/holdings*", _slow_first_holdings)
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

    try:
        await expect(page.get_by_test_id("total-portfolio-value")).to_contain_text("1,200", timeout=15000)
        print("TRACE", _json.dumps({"t": _stamp(), "ev": "RESULT", "ok": True}), flush=True)
    except AssertionError:
        txt = await page.get_by_test_id("total-portfolio-value").inner_text()
        print("TRACE", _json.dumps({"t": _stamp(), "ev": "RESULT", "ok": False, "text": txt[:80]}), flush=True)
        raise
