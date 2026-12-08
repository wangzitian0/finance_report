from __future__ import annotations

import re

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url


async def _assert_no_horizontal_overflow(page: Page, *, route_label: str) -> None:
    no_overflow = await page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert no_overflow, f"Mobile horizontal overflow detected on {route_label}"


@pytest.mark.e2e
@pytest.mark.smoke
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
        await expect(bottom_nav.get_by_role("link", name=target, exact=True)).to_be_visible(timeout=15000)
    add_button = bottom_nav.get_by_role("button", name="Add", exact=True)
    await expect(add_button).to_be_visible(timeout=15000)
    assert not await page.get_by_role("navigation", name="Sidebar navigation").is_visible()

    await expect(page.get_by_role("group", name="Report dimensions")).to_be_visible(timeout=15000)
    await expect(page.get_by_role("region", name="Three-statement cockpit")).to_be_visible(timeout=15000)
    await _assert_no_horizontal_overflow(page, route_label="/")

    await add_button.click()
    await expect(page.get_by_role("button", name=re.compile("Upload statement", re.I))).to_be_visible(timeout=10000)
    await expect(page.get_by_role("button", name=re.compile("Manual entry", re.I))).to_be_visible(timeout=10000)


@pytest.mark.e2e
@pytest.mark.smoke
async def test_mobile_pixel7_core_routes_no_overflow(
    mobile_authenticated_page: Page,
) -> None:
    """Verify core mobile routes render cleanly on Pixel 7 against the live backend."""
    page = mobile_authenticated_page
    route_checks = (
        ("/settings?tab=accounts", "Accounts"),
        ("/reconciliation?tab=matches", "Reconciliation Workbench"),
    )
    for route, heading in route_checks:
        await page.goto(get_url(route), wait_until="domcontentloaded")
        assert "/login" not in page.url
        await expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible(timeout=15000)
        await _assert_no_horizontal_overflow(page, route_label=route)

    await page.goto(get_url("/chat"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(page.locator("body")).to_be_visible(timeout=15000)
    await _assert_no_horizontal_overflow(page, route_label="/chat")
