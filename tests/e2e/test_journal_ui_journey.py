from __future__ import annotations

import asyncio
import re
from datetime import date
from decimal import Decimal

import httpx
import pytest
from playwright.async_api import Page, expect
from tests.benchmarks.statement_generators import generate_standard_operations_csv
from tests.fixtures.provider_review import (
    FixtureDisposition,
    FixtureEnvelope,
    approve_statement_with_fixture_review,
)

from tests.e2e._journey_helpers import (
    api_url,
    auth_headers,
    e2e_tls_verify,
    get_url,
    setup_runner_page,
)

MODAL_CLOSE_TIMEOUT_MS = 30000


async def _open_new_entry_modal(
    page: Page,
    prefix: str,
    *,
    description: str,
    rationale: str,
    line1_amount: str,
    line2_amount: str,
) -> None:
    await setup_runner_page(
        page, prefix, (("Operating Cash", "ASSET"), ("Owner Capital", "EQUITY"))
    )
    await page.goto(get_url("/journal"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(
        page.get_by_role("heading", name="Journal Entries", exact=True)
    ).to_be_visible(timeout=15000)
    await page.get_by_role("button", name="New Entry").click()
    await expect(
        page.get_by_role("heading", name="New Journal Entry", exact=True)
    ).to_be_visible(timeout=10000)
    await page.locator('input[placeholder="Description"]').fill(description)
    await page.locator('input[placeholder="Why this entry is correct"]').fill(rationale)
    line1_acc = page.get_by_role("combobox", name="Line 1 account")
    await expect(line1_acc).to_be_visible()
    await line1_acc.select_option(label="Operating Cash")
    await page.get_by_role("spinbutton", name="Line 1 amount").fill(line1_amount)
    await page.get_by_role("combobox", name="Line 2 account").select_option(
        label="Owner Capital"
    )
    await page.get_by_role("spinbutton", name="Line 2 amount").fill(line2_amount)


@pytest.mark.uc("UC-26")
@pytest.mark.e2e
@pytest.mark.known_invariant_gap(
    "articulation: cash_flow_bridge_failed (delta 500.00; unclassified cash 500.00, discrepancy 0.00)",
    reason="A hand-typed entry that moves cash against equity has no cash-flow activity: the statement leaves it unclassified",
)
async def test_journal_unbalanced_rejection_then_balanced_post(page: Page) -> None:
    memo_text = "Balanced Capital Injection"
    await _open_new_entry_modal(
        page,
        "journal_create",
        description=memo_text,
        rationale="Testing validation gate before posting balanced contribution",
        line1_amount="100.00",
        line2_amount="90.00",
    )
    await expect(page.get_by_text("⚠ Unbalanced or missing FX")).to_be_visible()
    await expect(page.get_by_role("button", name="Create Draft")).to_be_disabled()

    await page.get_by_role("spinbutton", name="Line 1 amount").fill("500.00")
    await page.get_by_role("spinbutton", name="Line 2 amount").fill("500.00")
    await page.locator("#postImmediately").check()
    await expect(page.get_by_text("✓ Balanced in SGD")).to_be_visible()
    submit_btn = page.get_by_role("button", name="Create & Post")
    await expect(submit_btn).to_be_enabled()
    calls: list[str] = []

    async def _record(response) -> None:
        if "/api/" in response.url and response.request.method != "GET":
            try:
                body = (await response.text())[:200]
            except Exception as exc:
                body = f"<{type(exc).__name__}>"
            calls.append(
                f"{response.request.method} {response.url} -> {response.status} {body}"
            )

    page.on("response", lambda r: asyncio.ensure_future(_record(r)))
    await submit_btn.click()
    try:
        await expect(
            page.get_by_role("heading", name="New Journal Entry", exact=True)
        ).not_to_be_visible(timeout=MODAL_CLOSE_TIMEOUT_MS)
    except AssertionError as exc:
        raise AssertionError(
            f"Journal modal stayed open {MODAL_CLOSE_TIMEOUT_MS}ms. Calls: {calls}. Alerts: {await page.locator('[role="alert"], [role="status"]').all_inner_texts()}"
        ) from exc
    await expect(page.get_by_text(memo_text)).to_be_visible(timeout=15000)


@pytest.mark.uc("UC-26")
@pytest.mark.e2e
async def test_journal_post_void_reversal_and_statement_provenance_lineage(
    page: Page,
) -> None:
    """Compact core_e2e proof: post journal entry -> void reversal -> statement ProvenanceBadge -> AccountLineageDrawer."""
    stmt_id = await setup_runner_page(
        page,
        "journal_void_lineage",
        (("Operating Cash", "ASSET"), ("Owner Capital", "EQUITY")),
        csv_bytes=generate_standard_operations_csv(),
    )
    async with httpx.AsyncClient(
        headers=await auth_headers(page), verify=e2e_tls_verify(), timeout=60.0
    ) as client:
        stmt_resp = await client.get(api_url(f"/statements/{stmt_id}"))
        assert stmt_resp.status_code == 200, stmt_resp.text
        stmt = stmt_resp.json()
        await approve_statement_with_fixture_review(
            client,
            api_url=api_url,
            statement_id=stmt_id,
            transactions=stmt["transactions"],
            dispositions={
                "consulting services revenue": FixtureDisposition(
                    "income", "INCOME", "Operations revenue", "CONSULTING"
                ),
                "commercial office lease rent": FixtureDisposition(
                    "expense", "EXPENSE", "Office lease", "RENT"
                ),
                "aws cloud hosting and saas": FixtureDisposition(
                    "expense", "EXPENSE", "Cloud SaaS", "SAAS"
                ),
                "business client dining dinner": FixtureDisposition(
                    "expense", "EXPENSE", "Client dining", "DINING"
                ),
            },
            envelope=FixtureEnvelope(
                currency="SGD",
                period_start=date(2025, 4, 1),
                period_end=date(2025, 4, 30),
                opening_balance=Decimal("10000.00"),
                closing_balance=Decimal("12800.00"),
                rationale="Deterministic operations CSV fixture facts.",
            ),
        )

    memo_text = "Manual Void Reversal Proof"
    await page.goto(get_url("/journal"), wait_until="domcontentloaded")
    assert "/login" not in page.url
    await expect(
        page.get_by_role("heading", name="Journal Entries", exact=True)
    ).to_be_visible(timeout=15000)
    await page.get_by_role("button", name="New Entry").click()
    await expect(
        page.get_by_role("heading", name="New Journal Entry", exact=True)
    ).to_be_visible(timeout=10000)
    await page.locator('input[placeholder="Description"]').fill(memo_text)
    await page.locator('input[placeholder="Why this entry is correct"]').fill(
        "Testing post and void reversal"
    )
    await page.get_by_role("combobox", name="Line 1 account").select_option(
        label="Operating Cash"
    )
    await page.get_by_role("spinbutton", name="Line 1 amount").fill("250.00")
    await page.get_by_role("combobox", name="Line 2 account").select_option(
        label="Owner Capital"
    )
    await page.get_by_role("spinbutton", name="Line 2 amount").fill("250.00")
    await page.locator("#postImmediately").check()
    async with page.expect_response(
        lambda r: "/api/journal-entries" in r.url and r.request.method == "POST"
    ) as create_info:
        await page.get_by_role("button", name="Create & Post").click()
    assert (await create_info.value).status == 201
    await expect(
        page.get_by_role("heading", name="New Journal Entry", exact=True)
    ).not_to_be_visible(timeout=MODAL_CLOSE_TIMEOUT_MS)

    entry_row = (
        page.locator("div.px-4")
        .filter(has_text=re.compile(rf"^\s*{re.escape(memo_text)}"))
        .first
    )
    await expect(entry_row).to_be_visible(timeout=15000)
    await entry_row.get_by_role("button", name="Void", exact=True).click()
    void_dialog = page.get_by_role("dialog", name="Void Journal Entry", exact=True)
    await expect(void_dialog).to_be_visible(timeout=10000)
    await void_dialog.get_by_placeholder("Enter reason for voiding this entry...").fill(
        "Reversal verification"
    )
    async with page.expect_response(
        lambda r: "/voidings" in r.url and r.request.method == "POST"
    ) as void_resp_info:
        await void_dialog.get_by_role("button", name="Void Entry", exact=True).click()
    assert (await void_resp_info.value).status == 200
    await expect(entry_row).to_contain_text("void", timeout=15000)
    await expect(
        page.locator("div.px-4").filter(has_text=f"VOID: {memo_text}").first
    ).to_be_visible(timeout=15000)

    await page.goto(
        get_url(
            "/reports?tab=income-statement&start=2025-04-01&end=2025-04-30&currency=SGD"
        ),
        wait_until="domcontentloaded",
    )
    await expect(
        page.get_by_role("heading", name="Income Statement", exact=True)
    ).to_be_visible(timeout=15000)
    provenance_badge = page.get_by_label("Provenance: Imported").first
    await expect(provenance_badge).to_be_visible(timeout=15000)
    imported_row = (
        page.locator("div.flex.justify-between").filter(has=provenance_badge).first
    )
    await imported_row.locator(
        'button[aria-label^="View source transactions for "]'
    ).click()
    lineage_sheet = page.get_by_role("dialog", name=re.compile(r"^Sources · "))
    await expect(lineage_sheet).to_be_visible(timeout=15000)
    await expect(
        lineage_sheet.get_by_role("list", name="Contributing transactions")
    ).to_be_visible(timeout=15000)
