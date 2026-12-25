from __future__ import annotations

import pytest
from playwright.async_api import Page, expect
from tests.benchmarks.statement_generators import generate_standard_operations_csv

from tests.e2e._journey_helpers import get_url, setup_runner_page, take_out_of_the_books


@pytest.mark.uc("UC-03")
@pytest.mark.e2e
@pytest.mark.no_ledger_journey(reason="Lists and creates accounts; it records no transaction")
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
    await expect(page.get_by_role("heading", name="Accounts", exact=True)).to_be_visible(timeout=15000)
    await expect(page.get_by_role("button", name="Add Account")).to_be_visible(timeout=10000)
    for text in ("Main Operating Cash", "Founding Equity", "Software Subscription"):
        await expect(page.get_by_text(text)).to_be_visible(timeout=10000)
    asset_tab = page.get_by_role("button", name="ASSET", exact=True)
    if await asset_tab.count() > 0:
        await asset_tab.click()
        await expect(page.get_by_text("Main Operating Cash")).to_be_visible()

    await page.get_by_role("button", name="Add Account").click()
    dialog = page.get_by_role("dialog", name="New Account")
    await expect(dialog).to_be_visible(timeout=5000)
    await dialog.get_by_placeholder("e.g., Cash on Hand").fill("UI Created Clearing Account")
    await dialog.get_by_label("Type *", exact=True).select_option("ASSET")
    async with page.expect_response(lambda r: "/api/accounts" in r.url and r.request.method == "POST") as create_info:
        await dialog.get_by_role("button", name="Create Account", exact=True).click()
    assert (await create_info.value).status == 201
    await expect(dialog).not_to_be_visible(timeout=10000)
    await expect(page.get_by_text("UI Created Clearing Account")).to_be_visible(timeout=10000)


@pytest.mark.uc("UC-13")
@pytest.mark.e2e
async def test_statement_detail_and_review_surface(page: Page) -> None:
    stmt_id = await setup_runner_page(
        page,
        "statements_journey",
        (("Operating Cash", "ASSET"),),
        csv_bytes=generate_standard_operations_csv(),
    )
    # The file proves itself, so it is in the books. The review surface is that of a statement that waits.
    await take_out_of_the_books(page, stmt_id)
    await page.goto(get_url(f"/statements/{stmt_id}"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(page.locator("body")).to_be_visible(timeout=15000)
    await expect(
        page.get_by_test_id("stage1-desktop-transaction-region").get_by_text("CONSULTING SERVICES REVENUE")
    ).to_be_visible(timeout=15000)

    approve_btn = page.get_by_role("button", name="Approve", exact=True)
    await expect(approve_btn).to_be_enabled(timeout=20000)
    async with page.expect_response(lambda r: f"/api/statements/{stmt_id}/approvals" in r.url) as approve_info:
        await approve_btn.click()
        dialog = page.locator('[role="dialog"]')
        await expect(dialog).to_be_visible(timeout=5000)
        await dialog.get_by_role("button", name="Approve", exact=True).click()
    assert (await approve_info.value).status == 200

    reviewed = await (await page.request.get(get_url(f"/api/statements/{stmt_id}/review"))).json()
    assert reviewed["status"] == "approved" and reviewed["stage1_status"] == "approved"
    je_resp = await page.request.get(get_url("/api/journal-entries?limit=10"))
    assert je_resp.status == 200 and (await je_resp.json())["total"] > 0
