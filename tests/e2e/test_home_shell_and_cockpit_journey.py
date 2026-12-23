from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import get_url


@pytest.mark.e2e
@pytest.mark.no_ledger_journey(reason="Checks the navigation of the shell; it records no transaction")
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


@pytest.mark.uc("UC-40", "UC-42")
@pytest.mark.e2e
@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 5000.00; unclassified cash 5000.00, discrepancy 0.00)",
    reason="A hand-typed entry that moves cash against a liability and equity has no cash-flow activity: the statement leaves it unclassified",
)
async def test_home_cockpit_and_dimension_navigation(authenticated_page_unique: Page) -> None:
    page = authenticated_page_unique
    entry_day = date.today().isoformat()
    created_ids: dict[str, str] = {}
    for name, acc_type in (
        ("Cockpit Cash", "ASSET"),
        ("Cockpit Card", "LIABILITY"),
        ("Cockpit Capital", "EQUITY"),
    ):
        acc_resp = await page.request.post(
            get_url("/api/accounts"),
            data={"name": name, "type": acc_type, "currency": "SGD"},
        )
        assert acc_resp.status == 201, await acc_resp.text()
        created_ids[acc_type] = (await acc_resp.json())["id"]

    entry_resp = await page.request.post(
        get_url("/api/journal-entries"),
        data={
            "entry_date": entry_day,
            "memo": "Cockpit Double-Entry Proof",
            "rationale": "Seed non-zero assets, liabilities, and equity for UC-40 cockpit proof.",
            "lines": [
                {"account_id": created_ids["ASSET"], "direction": "DEBIT", "amount": "5000.00", "currency": "SGD"},
                {
                    "account_id": created_ids["LIABILITY"],
                    "direction": "CREDIT",
                    "amount": "1200.00",
                    "currency": "SGD",
                },
                {
                    "account_id": created_ids["EQUITY"],
                    "direction": "CREDIT",
                    "amount": "3800.00",
                    "currency": "SGD",
                },
            ],
        },
    )
    assert entry_resp.status == 201, await entry_resp.text()
    entry_id = (await entry_resp.json())["id"]
    post_resp = await page.request.post(get_url(f"/api/journal-entries/{entry_id}/postings"))
    assert post_resp.status == 200, await post_resp.text()

    async with page.expect_response(
        lambda r: "/api/reports/balance-sheet" in r.url
        and f"as_of_date={entry_day}" in r.url
        and r.request.method == "GET"
    ) as report_resp:
        await page.goto(get_url(f"/?currency=SGD&end={entry_day}"), wait_until="domcontentloaded")
    bs_resp = await report_resp.value
    assert bs_resp.status == 200
    await expect(page.get_by_role("group", name="Report dimensions")).to_be_visible(timeout=15000)
    await expect(page.get_by_role("region", name="Three-statement cockpit")).to_be_visible(timeout=15000)
    period_1m = page.get_by_role("button", name="Period 1M", exact=True)
    async with page.expect_response(
        lambda r: "/api/reports/income-statement" in r.url and r.request.method == "GET"
    ) as period_inc_resp:
        await period_1m.click()
    assert (await period_inc_resp.value).status == 200
    await expect(period_1m).to_have_attribute("aria-pressed", "true", timeout=10000)
    await expect(page).to_have_url(re.compile(r"[?&]period=1M(?:&|$)"), timeout=10000)
    bs = await bs_resp.json()
    assets = Decimal(str(bs["total_assets"]))
    liabilities = Decimal(str(bs["total_liabilities"]))
    equity = Decimal(str(bs["total_equity"]))
    assert bs["is_balanced"] is True
    assert Decimal(str(bs["equation_delta"])) == Decimal("0.00")
    assert assets == Decimal("5000.00")
    assert liabilities == Decimal("1200.00")
    assert equity == Decimal("3800.00")
    assert assets == liabilities + equity

    balance_card = page.get_by_test_id("cockpit-card-balance-sheet")
    await expect(balance_card).to_contain_text("5,000", timeout=15000)
    await expect(balance_card).to_contain_text("1,200", timeout=15000)
    await expect(balance_card).to_contain_text("3,800", timeout=15000)
    await expect(page.get_by_role("button", name="View source transactions for Cockpit Cash")).to_be_visible(
        timeout=15000
    )
