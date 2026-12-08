from __future__ import annotations

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url


@pytest.mark.e2e
async def test_everyday_user_shell(authenticated_page: Page) -> None:
    page = authenticated_page
    await page.goto(get_url("/"), wait_until="domcontentloaded")
    nav = page.get_by_role("navigation", name="Sidebar navigation")
    await nav.get_by_role("link", name="Home", exact=True).wait_for()
    for target in ("Chat", "Audit", "More"):
        assert await nav.get_by_role("link", name=target, exact=True).is_visible(), f"sidebar target missing: {target}"
    assert await nav.get_by_role("button", name="Add").is_visible()
    await page.get_by_role("button", name="Workflow events").wait_for()
    assert await nav.get_by_role("link", name="Journal").count() == 0


@pytest.mark.e2e
async def test_home_cockpit_and_dimension_navigation(authenticated_page: Page) -> None:
    page = authenticated_page
    await page.goto(get_url("/"), wait_until="domcontentloaded")
    await expect(page.get_by_role("group", name="Report dimensions")).to_be_visible(timeout=15000)
    await expect(page.get_by_role("region", name="Three-statement cockpit")).to_be_visible(timeout=15000)
    async with page.expect_response(
        lambda r: "/api/reports/balance-sheet" in r.url and r.request.method == "GET"
    ) as report_resp:
        await page.get_by_role("button", name="Period 1M", exact=True).click()
    assert (await report_resp.value).status == 200
