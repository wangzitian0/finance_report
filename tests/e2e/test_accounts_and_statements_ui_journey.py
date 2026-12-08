from __future__ import annotations

import pytest
from playwright.async_api import Page, expect
from tests.benchmarks.statement_generators import generate_standard_operations_csv

from tests.e2e._journey_helpers import get_url, setup_runner_page


@pytest.mark.e2e
async def test_accounts_surface_and_balance_display(page: Page) -> None:
    await setup_runner_page(
        page,
        "accounts_journey",
        (
            ("Main Operating Cash", "ASSET"),
            ("Founding Equity", "EQUITY"),
            ("Software Subscription", "EXPENSE"),
        ),
    )
    await page.goto(get_url("/settings?tab=accounts"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(
        page.get_by_role("heading", name="Accounts", exact=True)
    ).to_be_visible(timeout=15000)
    await expect(page.get_by_role("button", name="Add Account")).to_be_visible(
        timeout=10000
    )
    for text in ("Main Operating Cash", "Founding Equity", "Software Subscription"):
        await expect(page.get_by_text(text)).to_be_visible(timeout=10000)
    asset_tab = page.get_by_role("button", name="ASSET", exact=True)
    if await asset_tab.count() > 0:
        await asset_tab.click()
        await expect(page.get_by_text("Main Operating Cash")).to_be_visible()


@pytest.mark.e2e
async def test_statement_detail_and_review_surface(page: Page) -> None:
    stmt_id = await setup_runner_page(
        page,
        "statements_journey",
        (("Operating Cash", "ASSET"),),
        csv_bytes=generate_standard_operations_csv(),
    )
    await page.goto(get_url(f"/statements/{stmt_id}"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(page.locator("body")).to_be_visible(timeout=15000)
    await expect(
        page.get_by_test_id("stage1-desktop-transaction-region").get_by_text(
            "CONSULTING SERVICES REVENUE"
        )
    ).to_be_visible(timeout=15000)

    acc_resp = await page.request.get(get_url("/api/accounts?limit=20"))
    assert acc_resp.status == 200
    operating_cash = next(
        a for a in (await acc_resp.json())["items"] if a["name"] == "Operating Cash"
    )
    await page.get_by_label("Custody account").select_option(operating_cash["id"])
    await page.get_by_role("button", name="Use standard confirmation note").click()
    async with page.expect_response(
        lambda r: f"/api/statements/{stmt_id}/review-envelopes" in r.url
    ) as env_info:
        await page.get_by_role("button", name="Confirm statement details").click()
    assert (await env_info.value).status == 200

    approve_btn = page.get_by_role("button", name="Approve", exact=True)
    await expect(approve_btn).to_be_enabled(timeout=20000)
    async with page.expect_response(
        lambda r: f"/api/statements/{stmt_id}/approvals" in r.url
    ) as approve_info:
        await approve_btn.click()
        dialog = page.locator('[role="dialog"]')
        await expect(dialog).to_be_visible(timeout=5000)
        await dialog.get_by_role("button", name="Approve", exact=True).click()
    assert (await approve_info.value).status == 200

    reviewed = await (
        await page.request.get(get_url(f"/api/statements/{stmt_id}/review"))
    ).json()
    assert reviewed["status"] == "approved" and reviewed["stage1_status"] == "approved"
    je_resp = await page.request.get(get_url("/api/journal-entries?limit=10"))
    assert je_resp.status == 200 and (await je_resp.json())["total"] > 0
