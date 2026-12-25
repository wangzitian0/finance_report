from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import httpx
import pytest
from playwright.async_api import Page, expect
from tests.fixtures.provider_review import FixtureEnvelope

from tests.e2e._journey_helpers import (
    assert_pinned_via_client,
    auth_headers,
    create_account,
    e2e_tls_verify,
    get_json,
    get_url,
    say_what_the_money_was,
    upload_parse_and_approve_csv,
    upload_statement,
    wait_for_statement,
)
from tests.e2e.journey_checkpoint import checkpoint

CURRENCY = "SGD"
CSV_HEADER = "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"
LOW_CONFIDENCE_CSV_HEADER = (
    "Statement Currency,Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"
)

@pytest.mark.uc("UC-20")
@pytest.mark.e2e
@pytest.mark.journey
async def test_proportion_of_low_confidence_data_is_measured(authenticated_page_unique: Page, record_property) -> None:
    """An answer about a payer holds for a file uploaded later, and the share left to confirm falls."""
    page = authenticated_page_unique
    async with httpx.AsyncClient(headers=await auth_headers(page), verify=e2e_tls_verify(), timeout=120.0) as client:
        await assert_pinned_via_client(client, record_property)
        account_id = await create_account(client, "Confidence Metrics Savings", currency=CURRENCY)
        valid_filename = f"confidence_valid_{uuid.uuid4().hex[:6]}.csv"
        valid_csv = "\n".join(
            [
                CSV_HEADER,
                "SGD,2026-01-01,2026-01-31,10000.00,20000.00,2026-01-05,Salary Credit ACME,5000.00",
                "SGD,2026-01-01,2026-01-31,10000.00,20000.00,2026-01-20,Salary Credit ACME,5000.00",
                "",
            ]
        )
        valid_id, valid_parsed = await upload_parse_and_approve_csv(
            client,
            filename=valid_filename,
            csv_bytes=valid_csv.encode("utf-8"),
            institution="Confidence Valid Bank",
            account_id=account_id,
            expected_txns=2,
            envelope=FixtureEnvelope(
                currency=CURRENCY,
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 31),
                opening_balance=Decimal("10000.00"),
                closing_balance=Decimal("20000.00"),
                rationale="The generated CSV declares these source facts.",
            ),
        )
        assert valid_parsed["balance_validated"] is True and valid_parsed["confidence_score"] >= 50
        before = await get_json(client, "/book/stats")
        assert before == {"movements": 2, "to_confirm": 2}
        await say_what_the_money_was(client, {"Salary Credit ACME": "SALARY"})

        later_filename = f"confidence_later_{uuid.uuid4().hex[:6]}.csv"
        later_csv = "\n".join(
            [CSV_HEADER, "SGD,2026-02-01,2026-02-28,20000.00,25000.00,2026-02-05,Salary Credit ACME,5000.00", ""]
        )
        await upload_parse_and_approve_csv(
            client,
            filename=later_filename,
            csv_bytes=later_csv.encode("utf-8"),
            institution="Confidence Valid Bank",
            account_id=account_id,
            expected_txns=1,
            envelope=FixtureEnvelope(
                currency=CURRENCY,
                period_start=date(2026, 2, 1),
                period_end=date(2026, 2, 28),
                opening_balance=Decimal("20000.00"),
                closing_balance=Decimal("25000.00"),
                rationale="The generated CSV declares these source facts.",
            ),
        )
        # Nobody answered anything about the row of the later file.
        after = await get_json(client, "/book/stats")
        assert after == {"movements": 3, "to_confirm": 0}
        share_before = Decimal(before["to_confirm"]) / Decimal(before["movements"])
        share_after = Decimal(after["to_confirm"]) / Decimal(after["movements"])

        low_filename = f"confidence_low_{uuid.uuid4().hex[:6]}.csv"
        low_csv = "\n".join(
            [
                LOW_CONFIDENCE_CSV_HEADER,
                "SGD,25000.00,99999.00,2026-03-10,Unverified Expense,-500.00",
                "",
            ]
        )
        low_id = await upload_statement(
            client,
            filename=low_filename,
            content=low_csv.encode("utf-8"),
            content_type="text/csv",
            institution="Confidence Low Score Bank",
            account_id=account_id,
        )
        low_parsed = await wait_for_statement(
            client,
            low_id,
            poll_seconds=0.5,
            target_statuses=("parsed", "approved", "rejected"),
            fail_statuses=(),
        )
        assert (
            low_parsed["balance_validated"] is False
            and low_parsed["confidence_score"] < 50
            and len(low_parsed["transactions"]) == 1
        )

        stmts = (await get_json(client, "/statements"))["items"]
        low_count = sum(
            1
            for s in stmts
            if (s["confidence_score"] is not None and s["confidence_score"] < 50) or s["balance_validated"] is False
        )
        assert (len(stmts), low_count) == (3, 1)

    await page.goto(get_url("/upload"), wait_until="domcontentloaded")
    await page.locator("main").wait_for(state="visible", timeout=30000)
    await expect(page.get_by_text("3 total")).to_be_visible(timeout=30000)
    for fname, status_label in (
        (valid_filename, "Approved"),
        (later_filename, "Approved"),
        (low_filename, "Ready to review"),
    ):
        row = page.locator(".relative.block").filter(has_text=fname)
        await expect(row).to_be_visible(timeout=30000)
        await expect(row).to_contain_text(status_label)
    for k, v in {
        "to_confirm_share_before": str(share_before),
        "to_confirm_share_after": str(share_after),
        "statement_low_confidence_count": str(low_count),
    }.items():
        record_property(k, v)
    checkpoint(record_property, "UC-20")
