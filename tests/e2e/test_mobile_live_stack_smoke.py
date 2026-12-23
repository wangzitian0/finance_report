from __future__ import annotations

import re

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url


async def _assert_no_horizontal_overflow(page: Page, *, route_label: str) -> None:
    no_overflow = await page.evaluate(
        "() => document.documentElement.scrollWidth <= window.innerWidth + 1"
    )
    assert no_overflow, f"Mobile horizontal overflow detected on {route_label}"


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.no_ledger_journey(
    reason="Checks the phone shell and cockpit; it records no transaction"
)
async def test_mobile_pixel7_shell_and_cockpit_live_stack(
    mobile_authenticated_page: Page,
) -> None:
    """Verify Pixel 7 mobile shell, bottom tabs, AddSheet, and live cockpit without mocks."""
    page = mobile_authenticated_page
    await page.goto(get_url("/"), wait_until="domcontentloaded")
    assert "/login" not in page.url

    bottom_nav = page.get_by_role("navigation", name="Primary")
    await expect(bottom_nav).to_be_visible(timeout=15000)
    for target in ("Home", "Chat", "Audit", "More"):
        await expect(
            bottom_nav.get_by_role("link", name=target, exact=True)
        ).to_be_visible(timeout=15000)
    add_button = bottom_nav.get_by_role("button", name="Add", exact=True)
    await expect(add_button).to_be_visible(timeout=15000)
    assert not await page.get_by_role(
        "navigation", name="Sidebar navigation"
    ).is_visible()

    await expect(page.get_by_role("group", name="Report dimensions")).to_be_visible(
        timeout=15000
    )
    await expect(
        page.get_by_role("region", name="Three-statement cockpit")
    ).to_be_visible(timeout=15000)
    await _assert_no_horizontal_overflow(page, route_label="/")

    period_1m = page.get_by_role("button", name="Period 1M", exact=True)
    await expect(period_1m).to_be_visible(timeout=15000)
    async with page.expect_response(
        lambda r: "/api/reports/balance-sheet" in r.url and r.request.method == "GET"
    ) as report_resp:
        await period_1m.click()
    assert (await report_resp.value).status == 200
    await expect(period_1m).to_have_attribute("aria-pressed", "true", timeout=10000)
    await _assert_no_horizontal_overflow(page, route_label="/ (Period 1M)")

    await add_button.click()
    await expect(
        page.get_by_role("button", name=re.compile("Upload statement", re.I))
    ).to_be_visible(timeout=10000)
    await expect(
        page.get_by_role("button", name=re.compile("Manual entry", re.I))
    ).to_be_visible(timeout=10000)


@pytest.mark.e2e
@pytest.mark.smoke
@pytest.mark.no_ledger_journey(
    reason="Checks that the phone routes render; it records no transaction"
)
async def test_mobile_pixel7_core_routes_no_overflow(
    mobile_authenticated_page: Page,
) -> None:
    """Verify core mobile routes render cleanly on Pixel 7 against the live backend."""
    page = mobile_authenticated_page
    route_checks = (
        ("/upload", "Upload"),
        ("/settings?tab=accounts", "Accounts"),
        ("/reconciliation?tab=matches", "Reconciliation Workbench"),
    )
    for route, heading in route_checks:
        await page.goto(get_url(route), wait_until="domcontentloaded")
        assert "/login" not in page.url
        await expect(
            page.get_by_role("heading", name=heading, exact=True)
        ).to_be_visible(timeout=15000)
        if route == "/upload":
            await expect(page.get_by_test_id("upload-mode-statement")).to_be_visible(
                timeout=15000
            )
        await _assert_no_horizontal_overflow(page, route_label=route)

    async with page.expect_response(
        lambda r: "/api/reports/balance-sheet" in r.url and r.request.method == "GET"
    ) as balance_sheet_resp:
        await page.goto(
            get_url("/reports?tab=balance-sheet"), wait_until="domcontentloaded"
        )
    assert "/login" not in page.url
    assert (await balance_sheet_resp.value).status == 200
    await expect(
        page.get_by_role("heading", name="Balance Sheet", exact=True)
    ).to_be_visible(timeout=15000)
    await _assert_no_horizontal_overflow(page, route_label="/reports?tab=balance-sheet")

    await page.goto(get_url("/chat"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(
        page.get_by_role("heading", name="AI Advisor", exact=True)
    ).to_be_visible(timeout=15000)
    await expect(page.locator("textarea").first).to_be_visible(timeout=15000)
    await expect(page.get_by_role("button", name="Send", exact=True)).to_be_visible(
        timeout=15000
    )
    await _assert_no_horizontal_overflow(page, route_label="/chat")
