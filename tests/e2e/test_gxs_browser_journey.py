from __future__ import annotations

import csv
import json
import re
import time
import uuid
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from playwright.async_api import Page, expect

from tests.e2e._journey_helpers import (
    assert_pinned_via_page,
    assert_statement_rows_equal,
    get_url,
    poll_statement_via_page,
    upload_statement_via_ui,
)
from tests.e2e.journey_checkpoint import checkpoint
from tests.e2e.pdf_fixture_paths import committed_fixture_pdf

EXPECTED_PATH = Path(__file__).resolve().parents[2] / "tests/fixtures/pdf/generated/gxs_statement_fixture_expected.json"
CATEGORIES = {
    "Interest Earned": "INTEREST",
    "PayNow from ALVIN GOH": "OTHER_INCOME",
    "Payment to GrabPay Wallet": "TRANSPORT",
    "PayNow to MERCHANT HAWKER": "DINING",
}


@pytest.mark.uc("UC-05", "UC-21", "UC-42", "UC-45", "UC-46")
@pytest.mark.e2e
@pytest.mark.tier3
@pytest.mark.critical
@pytest.mark.llm
async def test_gxs_browser_upload_to_saved_package(
    authenticated_page_unique: Page, tmp_path: Path, record_property
) -> None:
    started, page, expected = (
        time.monotonic(),
        authenticated_page_unique,
        json.loads(EXPECTED_PATH.read_text()),
    )
    await assert_pinned_via_page(page, record_property)

    pdf = tmp_path / "gxs-browser-proof.pdf"
    pdf.write_bytes(
        committed_fixture_pdf("gxs_statement_fixture.pdf").read_bytes()
        + f"\n% generated browser proof {uuid.uuid4()}\n".encode()
    )
    statement_id = await upload_statement_via_ui(
        page,
        institution="GXS Generated Browser Proof",
        file_path=pdf,
    )
    record_property("source_statement_id", statement_id)
    checkpoint(record_property, "UC-05")

    source = await poll_statement_via_page(page, statement_id, target_statuses=("approved",))
    assert source["status"] == "approved", source.get("validation_error")
    assert_statement_rows_equal(source["transactions"], expected["events"])
    checkpoint(record_property, "UC-05")

    # The file proved itself and is in the books. The owner says what each payer's money was.
    await page.goto(get_url(f"/statements/{statement_id}"))
    books = page.get_by_role("region", name="Transactions")
    for text, category in CATEGORIES.items():
        choice = books.get_by_label(f"Category of {text}", exact=True).first
        if await choice.input_value() == category:
            continue
        async with page.expect_response(
            lambda r: "/book/judgements" in r.url and r.request.method == "PUT"
        ) as pending:
            await choice.select_option(category)
        assert (await pending.value).status == 204
    for text, category in CATEGORIES.items():
        for choice in await books.get_by_label(f"Category of {text}", exact=True).all():
            await expect(choice).to_have_value(category)
    record_property("browser_economic_review_decisions", len(CATEGORIES))

    entries_resp = await page.request.get(get_url("/api/journal-entries?limit=100"))
    assert entries_resp.status == 200
    entries = (await entries_resp.json())["items"]
    booked = Counter(e["memo"] for e in entries if e["source_type"] == "book" and e["status"] == "posted")
    assert all(booked[text] == count for text, count in Counter(t["description"] for t in source["transactions"]).items())
    checkpoint(record_property, "UC-21", "UC-26")

    # The package is trusted once the owner has confirmed the statement's own account, for which "bank account" was
    # only the suggestion of the statement (#3508). The accounts of the categories are classified already.
    await page.goto(get_url("/settings?tab=accounts"))
    await page.get_by_role("button", name="Review 1 account", exact=True).click()
    natures = page.get_by_role("dialog", name="What are these accounts?", exact=True)
    await natures.get_by_role("button", name="Confirm 1 account", exact=True).click()
    await expect(natures).not_to_be_visible()

    statement = expected["statement"]
    await page.goto(get_url(f"/reports?tab=package&start={statement['period_start']}&end={statement['period_end']}"))
    await page.get_by_role("button", name="US-like", exact=True).click()
    async with page.expect_response(lambda r: "/reports/package/snapshots" in r.url) as pending:
        await page.get_by_role("button", name="Generate Snapshot", exact=True).click()
    generated = await pending.value
    assert generated.status == 200
    snapshot = await generated.json()
    document = snapshot["document"]
    assert (
        snapshot["status"] == "trusted"
        and document["snapshot_id"] == snapshot["id"]
        and document["package_decision_id"]
        and document["input_manifest"]
    )
    assert all(item["decision_id"] for item in document["input_manifest"])
    manifest_refs = {ref for item in document["input_manifest"] for ref in item["input_refs"]}
    source_review_resp = await page.request.get(get_url(f"/api/statements/{statement_id}/review"))
    assert source_review_resp.status == 200
    source_review = await source_review_resp.json()
    source_manifest = [
        item
        for item in document["input_manifest"]
        if any(r.startswith("statement_result:") for r in item["input_refs"])
    ]
    assert (
        len(source_manifest) == 1
        and source_manifest[0]["target_kind"] == "statement_extraction_result"
        and source_manifest[0]["target_version"] == source_review["source_result_digest"]
        and f"account:{source_review['account_id']}" in manifest_refs
        and any(r.startswith("source_document:") for r in source_manifest[0]["input_refs"])
    )
    snaps_list_resp = await page.request.get(get_url("/api/reports/package/snapshots"))
    assert snaps_list_resp.status == 200
    assert snapshot["id"] in {item["id"] for item in await snaps_list_resp.json()}
    await page.reload()
    await page.get_by_role("button", name="US-like", exact=True).click()
    await page.get_by_role("button", name="Reopen", exact=True).click()
    await expect(page.get_by_text(f"Frozen snapshot {snapshot['id']}", exact=True)).to_be_visible()
    for fmt in ("JSON", "CSV"):
        async with page.expect_download() as pending:
            await page.locator("button").filter(has_text=re.compile(f"^{fmt}$")).click()
        await (await pending.value).save_as(str(tmp_path / f"package.{fmt.lower()}"))

    artifact = json.loads((tmp_path / "package.json").read_text())
    sections = artifact["document"]["sections"]
    income = sum(
        (Decimal(r["amount"]) for r in expected["events"] if r["direction"] == "IN"),
        Decimal("0"),
    )
    expense = sum(
        (Decimal(r["amount"]) for r in expected["events"] if r["direction"] == "OUT"),
        Decimal("0"),
    )
    cf_summary = sections["cash_flow"]["summary"]
    assert (
        artifact["document"] == snapshot["document"]
        and (artifact["start_date"], artifact["end_date"]) == (statement["period_start"], statement["period_end"])
        and Decimal(sections["balance_sheet"]["total_assets"]) == Decimal(statement["closing_balance"])
        and Decimal(cf_summary["beginning_cash"]) == Decimal(statement["opening_balance"])
        and Decimal(cf_summary["ending_cash"]) == Decimal(statement["closing_balance"])
        and Decimal(sections["income_statement"]["total_income"]) == income
        and Decimal(sections["income_statement"]["total_expenses"]) == expense
        and Decimal(sections["income_statement"]["net_income"]) == income - expense
        and sections["balance_sheet"]["is_balanced"] is True
        and sections["cash_flow"]["proof_state"] == "proven"
    )
    with (tmp_path / "package.csv").open() as exported:
        rows = list(csv.DictReader(exported))
    expected_refs = "|".join(
        sorted(f"{item['decision_id']}@{ref}" for item in document["input_manifest"] for ref in item["input_refs"])
    )
    csv_amounts = {r["line_id"]: Decimal(r["amount"]) for r in rows if r["amount"]}
    assert (
        rows
        and all(r["input_decision_references"] == expected_refs for r in rows)
        and {r["line_id"] for r in rows} == {ln["line_id"] for ln in sections["traceability_appendix"]["lines"]}
        and csv_amounts["balance_sheet.total_assets"] == Decimal(statement["closing_balance"])
        and csv_amounts["income_statement.total_income"] == income
        and csv_amounts["income_statement.total_expenses"] == expense
    )

    cutoff = (date.fromisoformat(statement["period_start"]) + timedelta(days=14)).isoformat()
    mid_resp = await page.request.get(
        get_url("/api/reports/package"),
        params={
            "start_date": statement["period_start"],
            "end_date": cutoff,
            "as_of_date": cutoff,
            "currency": statement["currency"],
        },
    )
    assert mid_resp.status == 200
    midperiod = await mid_resp.json()
    mid_sections, included = (
        midperiod["sections"],
        [r for r in expected["events"] if r["date"] <= cutoff],
    )
    mid_income = sum((Decimal(r["amount"]) for r in included if r["direction"] == "IN"), Decimal("0"))
    mid_expense = sum(
        (Decimal(r["amount"]) for r in included if r["direction"] == "OUT"),
        Decimal("0"),
    )
    assert (
        Decimal(mid_sections["income_statement"]["total_income"]) == mid_income
        and Decimal(mid_sections["income_statement"]["total_expenses"]) == mid_expense
        and Decimal(mid_sections["balance_sheet"]["total_assets"])
        == Decimal(statement["opening_balance"]) + mid_income - mid_expense
    )
    checkpoint(record_property, "UC-40", "UC-42", "UC-45")

    income_line = next(
        ln for ln in mid_sections["traceability_appendix"]["lines"] if ln["line_id"] == "income_statement.total_income"
    )
    details_resp = await page.request.get(
        get_url("/api/reports/package/line-details"),
        params={
            "start_date": statement["period_start"],
            "end_date": cutoff,
            "as_of_date": cutoff,
            "currency": statement["currency"],
            "line_id": "income_statement.total_income",
            "anchor": "source_anchor",
            "limit": 500,
        },
    )
    assert details_resp.status == 200
    income_details = (await details_resp.json())["details"]
    assert (
        income_line["source_anchor"]["detail_count"] > 0
        and len(income_details) == income_line["source_anchor"]["detail_count"]
        and any(d["decision_id"] for d in income_details)
    )
    checkpoint(record_property, "UC-48")
    source_detail_resp = await page.request.get(get_url(f"/api/statements/{statement_id}"))
    assert source_detail_resp.status == 200
    cash_account_id = (await source_detail_resp.json())["account_id"]
    accounts_resp = await page.request.get(get_url("/api/accounts?limit=100"))
    assert accounts_resp.status == 200
    income_account = next(
        (acc for acc in (await accounts_resp.json())["items"] if acc["type"] == "INCOME"),
        None,
    )
    assert cash_account_id and income_account is not None
    draft_resp = await page.request.post(
        get_url("/api/journal-entries"),
        data={
            "entry_date": statement["period_end"],
            "memo": "Later independent fixture income",
            "rationale": "Generated post-snapshot change verifies frozen artifact stability.",
            "lines": [
                {
                    "account_id": cash_account_id,
                    "direction": "DEBIT",
                    "amount": "1.00",
                    "currency": statement["currency"],
                },
                {
                    "account_id": income_account["id"],
                    "direction": "CREDIT",
                    "amount": "1.00",
                    "currency": statement["currency"],
                },
            ],
        },
    )
    assert draft_resp.status == 201
    draft_id = (await draft_resp.json())["id"]
    post_resp = await page.request.post(get_url(f"/api/journal-entries/{draft_id}/postings"))
    assert post_resp.status == 200
    live_inc_resp = await page.request.get(
        get_url("/api/reports/income-statement"),
        params={
            "start_date": statement["period_start"],
            "end_date": statement["period_end"],
            "currency": statement["currency"],
        },
    )
    assert live_inc_resp.status == 200
    assert Decimal(str((await live_inc_resp.json())["total_income"])) == income + Decimal("1.00")
    recheck_snap_resp = await page.request.get(get_url(f"/api/reports/package/snapshots/{snapshot['id']}"))
    assert recheck_snap_resp.status == 200 and (await recheck_snap_resp.json())["document"] == snapshot["document"]
    for fmt in ("json", "csv"):
        exp_recheck = await page.request.get(
            get_url(f"/api/reports/package/snapshots/{snapshot['id']}/exports?format={fmt}")
        )
        assert exp_recheck.status == 200
        assert (await exp_recheck.body()) == (tmp_path / f"package.{fmt}").read_bytes()
    checkpoint(record_property, "UC-46")
    (tmp_path / "midperiod-package.json").write_text(json.dumps(midperiod, indent=2))
    for k, v in {
        "midperiod_source_and_amount_oracle": "passed",
        "browser_saved_package_oracle": "passed",
        "browser_journey_seconds": round(time.monotonic() - started, 2),
    }.items():
        record_property(k, v)
    await page.screenshot(path=str(tmp_path / "saved-package.png"), full_page=True)
