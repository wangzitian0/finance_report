"""A phone user photographs a bank slip, reviews what was read off it and approves it (UC-12).

The picture carries its own statement, with amounts of this run, and the stubbed
model reads it from the bytes it received (``_stub_llm.picture_of_statement``).
The rows that reach the ledger are therefore proof that the model got this
picture: a canned answer has neither these amounts nor the digest of these bytes.
"""

from __future__ import annotations

import secrets
from decimal import Decimal

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import assert_pinned_via_page, get_url, poll_statement_via_page
from tests.e2e._stub_llm import picture_mark, picture_of_statement

PERIOD_START, PERIOD_END = "2026-03-01", "2026-03-31"
OPENING = Decimal("500.00")


def _random_amount(floor: int) -> Decimal:
    return Decimal(floor * 100 + secrets.randbelow(5000)) / 100


@pytest.mark.uc("UC-12")
@pytest.mark.e2e
async def test_phone_camera_picture_is_read_reviewed_and_posted(
    mobile_authenticated_page_unique: Page, record_property
) -> None:
    page = mobile_authenticated_page_unique
    await assert_pinned_via_page(page, record_property)

    spent, earned = _random_amount(20), _random_amount(1)
    closing = OPENING - spent + earned
    rows = [
        ("2026-03-05", "Dining Hawker Stall", spent, "OUT", OPENING - spent),
        ("2026-03-20", "Interest Earned", earned, "IN", closing),
    ]
    picture = picture_of_statement(
        {
            "institution": "Camera Proof Bank",
            "account_last4": f"{secrets.randbelow(10000):04d}",
            "currency": "SGD",
            "period_start": PERIOD_START,
            "period_end": PERIOD_END,
            "opening_balance": str(OPENING),
            "closing_balance": str(closing),
            "transactions": [
                {
                    "date": day,
                    "description": description,
                    "amount": str(amount),
                    "direction": direction,
                    "reference": None,
                    "currency": "SGD",
                    "balance_after": str(balance),
                    "page": 1,
                }
                for day, description, amount, direction, balance in rows
            ],
        }
    )
    name = f"camera-{secrets.token_hex(4)}.png"

    await page.goto(get_url("/upload"), wait_until="domcontentloaded")
    await page.get_by_test_id("upload-mode-receipt").tap()
    camera = page.get_by_test_id("uploader-camera-receipt")
    await expect(camera).to_have_attribute("capture", "environment")
    await expect(camera).to_have_attribute("accept", "image/*")
    # The button of the phone user, not the input behind it: it has to open the camera input.
    async with page.expect_file_chooser() as chooser_info:
        await page.get_by_test_id("uploader-capture-receipt").tap()
    chooser = await chooser_info.value
    assert await chooser.element.get_attribute("data-testid") == "uploader-camera-receipt"
    await chooser.set_files({"name": name, "mimeType": "image/png", "buffer": picture})
    await expect(page.locator("p.font-medium", has_text=name)).to_be_visible(timeout=10000)
    async with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.split("?", 1)[0].endswith("/api/statements"),
        timeout=60000,
    ) as upload_info:
        await page.get_by_role("button", name="Upload & Parse Statement").tap()
    upload = await upload_info.value
    assert upload.status in (200, 201, 202), await upload.text()
    statement_id = (await upload.json())["id"]

    parsed = await poll_statement_via_page(page, statement_id, timeout_ms=60000, poll_ms=1000)
    assert parsed["status"] == "parsed", parsed.get("validation_error")
    mark = picture_mark(picture)
    assert sorted(
        (t["txn_date"], t["description"], Decimal(str(t["amount"])), t["direction"]) for t in parsed["transactions"]
    ) == [(day, f"{description} {mark}", amount, direction) for day, description, amount, direction, _ in rows]

    await page.locator(f'a[href="/statements/{statement_id}"]').filter(has_text=name).tap()
    review = page.get_by_test_id("stage1-mobile-transaction-list")
    for _, description, _, _, _ in rows:
        await expect(review.get_by_text(f"{description} {mark}")).to_be_visible(timeout=20000)
    approve = page.get_by_role("button", name="Approve", exact=True)
    await expect(approve).to_be_enabled(timeout=30000)
    async with page.expect_response(
        lambda r: f"/api/statements/{statement_id}/approvals" in r.url and r.request.method == "POST"
    ) as approval_info:
        await approve.tap()
        dialog = page.locator('[role="dialog"]')
        await expect(dialog).to_be_visible(timeout=5000)
        await dialog.get_by_role("button", name="Approve", exact=True).tap()
    assert (await approval_info.value).status == 200

    sheet = await page.request.get(
        get_url("/api/reports/balance-sheet"), params={"as_of_date": PERIOD_END, "currency": "SGD"}
    )
    assert sheet.status == 200, await sheet.text()
    assert Decimal(str((await sheet.json())["total_assets"])) == closing
    income = await page.request.get(
        get_url("/api/reports/income-statement"),
        params={"start_date": PERIOD_START, "end_date": PERIOD_END, "currency": "SGD"},
    )
    assert income.status == 200, await income.text()
    totals = await income.json()
    assert (Decimal(str(totals["total_income"])), Decimal(str(totals["total_expenses"]))) == (earned, spent)
