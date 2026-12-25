from __future__ import annotations

import json
import re
import uuid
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
from tests.e2e.pdf_fixture_paths import committed_fixture_pdf

EXPECTED_PATH = (
    Path(__file__).resolve().parents[2]
    / "tests/fixtures/pdf/generated/gxs_statement_fixture_expected.json"
)


@pytest.mark.uc("UC-05", "UC-13", "UC-14")
@pytest.mark.e2e
async def test_ci_pdf_sse_stub_preview_mismatch_reject_and_post(
    authenticated_page_unique: Page, tmp_path: Path, record_property
) -> None:
    """PR CI proof: PDF upload -> PyMuPDF -> SSE stub -> MinIO -> PdfPreviewPane blob: -> mismatch reject -> valid post."""
    page = authenticated_page_unique
    expected = json.loads(EXPECTED_PATH.read_text())
    await assert_pinned_via_page(page, record_property)

    pdf = tmp_path / "gxs-ci-stub.pdf"
    pdf.write_bytes(
        committed_fixture_pdf("gxs_statement_fixture.pdf").read_bytes()
        + f"\n% ci sse stub proof {uuid.uuid4()}\n".encode()
    )

    statement_id = await upload_statement_via_ui(
        page,
        institution="GXS",
        file_path=pdf,
    )
    parsed = await poll_statement_via_page(
        page, statement_id, timeout_ms=60000, poll_ms=1000
    )
    # The file proves itself, so it is in the books without a click.
    assert parsed["status"] == "approved", parsed.get("validation_error")
    assert_statement_rows_equal(parsed["transactions"], expected["events"])

    await _take_out_of_the_books(page, statement_id)

    await page.goto(
        get_url(f"/statements/{statement_id}"), wait_until="domcontentloaded"
    )
    preview_iframe = page.locator('iframe[title="Statement PDF preview"]')
    await expect(preview_iframe).to_be_visible(timeout=20000)
    iframe_src = await preview_iframe.get_attribute("src")
    assert iframe_src and iframe_src.startswith("blob:"), (
        f"Unexpected PDF preview src: {iframe_src!r}"
    )

    # Trigger balance-mismatch via RunAgainPanel note="MISMATCH" -> Approve disabled -> Reject.
    run_submit = page.get_by_test_id("run-again-submit")
    await expect(run_submit).to_be_enabled(timeout=30000)
    await page.get_by_placeholder("What should the parser look at?").fill("MISMATCH")
    async with page.expect_response(
        lambda r: f"/api/statements/{statement_id}/runs" in r.url
        and r.request.method == "POST"
    ) as mismatch_run_info:
        await run_submit.click()
    assert (await mismatch_run_info.value).status == 202

    mismatched = await poll_statement_via_page(
        page, statement_id, timeout_ms=60000, poll_ms=1000
    )
    assert mismatched["balance_validated"] is False
    await page.reload(wait_until="domcontentloaded")
    await expect(page.get_by_text("Closing Mismatch")).to_be_visible(timeout=15000)
    approve_btn = page.get_by_role("button", name="Approve", exact=True)
    await expect(approve_btn).to_be_disabled(timeout=15000)

    await page.get_by_role("button", name="Reject", exact=True).click()
    reject_dialog = page.get_by_role("dialog", name="Reject Statement", exact=True)
    await expect(reject_dialog).to_be_visible(timeout=5000)
    async with page.expect_response(
        lambda r: f"/api/statements/{statement_id}/rejections" in r.url
        and r.request.method == "POST"
    ) as reject_info:
        await reject_dialog.get_by_role("button", name="Reject", exact=True).click()
    reject_resp = await reject_info.value
    assert reject_resp.status == 200
    rejected_payload = await reject_resp.json()
    assert rejected_payload["status"] in ("rejected", "parsing", "parsed")

    # Reject enqueues an automatic valid re-parse (without the MISMATCH note). Wait for it to finish.
    valid_stmt = await poll_statement_via_page(
        page, statement_id, timeout_ms=60000, poll_ms=1000, target_statuses=("parsed",)
    )
    assert valid_stmt["balance_validated"] is True
    await page.reload(wait_until="domcontentloaded")
    await expect(page.get_by_text("Closing Valid")).to_be_visible(timeout=15000)
    await expect(approve_btn).to_be_enabled(timeout=30000)

    async with page.expect_response(
        lambda r: f"/api/statements/{statement_id}/approvals" in r.url
        and r.request.method == "POST"
    ) as approve_info:
        await approve_btn.click()
        approve_dialog = page.locator('[role="dialog"]')
        await expect(approve_dialog).to_be_visible(timeout=5000)
        await approve_dialog.get_by_role("button", name="Approve", exact=True).click()
    assert (await approve_info.value).status == 200
    await expect(
        page.get_by_text(
            "Statement approved. Its transactions are in your reports.", exact=True
        )
    ).to_be_visible(timeout=15000)

    stmt_meta = expected["statement"]
    bs_resp = await page.request.get(
        get_url("/api/reports/balance-sheet"),
        params={
            "as_of_date": stmt_meta["period_end"],
            "currency": stmt_meta["currency"],
        },
    )
    assert bs_resp.status == 200, await bs_resp.text()
    bs = await bs_resp.json()
    assert bs["is_balanced"] is True
    assert Decimal(str(bs["total_assets"])) == Decimal(stmt_meta["closing_balance"])

    inc_resp = await page.request.get(
        get_url("/api/reports/income-statement"),
        params={
            "start_date": stmt_meta["period_start"],
            "end_date": stmt_meta["period_end"],
            "currency": stmt_meta["currency"],
        },
    )
    assert inc_resp.status == 200, await inc_resp.text()
    inc = await inc_resp.json()
    expected_income = sum(
        (Decimal(r["amount"]) for r in expected["events"] if r["direction"] == "IN"),
        Decimal("0"),
    )
    expected_expense = sum(
        (Decimal(r["amount"]) for r in expected["events"] if r["direction"] == "OUT"),
        Decimal("0"),
    )
    assert Decimal(str(inc["total_income"])) == expected_income
    assert Decimal(str(inc["total_expenses"])) == expected_expense
    assert Decimal(str(inc["net_income"])) == expected_income - expected_expense


async def _take_out_of_the_books(page: Page, statement_id: str) -> None:
    """A person rejects a statement. It is read once more, and then it waits for them."""
    taken_out = await page.request.post(
        get_url(f"/api/statements/{statement_id}/rejections"), data={}
    )
    assert taken_out.status == 200, await taken_out.text()
    await poll_statement_via_page(
        page, statement_id, timeout_ms=60000, poll_ms=1000, target_statuses=("parsed",)
    )


async def _upload_gxs_pdf(page: Page, tmp_path: Path, name: str) -> tuple[str, Path]:
    """Upload a fresh copy of the committed GXS fixture through the upload page and wait for its rows."""
    pdf = tmp_path / name
    pdf.write_bytes(
        committed_fixture_pdf("gxs_statement_fixture.pdf").read_bytes()
        + f"\n% ci sse stub proof {uuid.uuid4()}\n".encode()
    )
    statement_id = await upload_statement_via_ui(page, institution="GXS", file_path=pdf)
    parsed = await poll_statement_via_page(
        page, statement_id, timeout_ms=60000, poll_ms=1000
    )
    assert parsed["status"] == "approved", parsed.get("validation_error")
    return statement_id, pdf


@pytest.mark.uc("UC-48")
@pytest.mark.e2e
async def test_balance_sheet_amount_leads_by_clicks_to_the_pdf_it_came_from(
    authenticated_page_unique: Page, tmp_path: Path, record_property
) -> None:
    """Balance sheet amount -> its transactions -> source lineage -> the statement page -> the uploaded PDF."""
    page = authenticated_page_unique
    await assert_pinned_via_page(page, record_property)
    statement_id, pdf = await _upload_gxs_pdf(page, tmp_path, "gxs-provenance.pdf")

    expected = json.loads(EXPECTED_PATH.read_text())["statement"]
    cutoff = expected["period_end"]
    sheet = await page.request.get(
        get_url("/api/reports/balance-sheet"),
        params={"as_of_date": cutoff, "currency": "SGD"},
    )
    assert sheet.status == 200, await sheet.text()
    [asset] = (await sheet.json())["assets"]
    assert Decimal(str(asset["amount"])) == Decimal(expected["closing_balance"])

    await page.goto(
        get_url(f"/reports?tab=balance-sheet&end={cutoff}&currency=SGD"),
        wait_until="domcontentloaded",
    )
    await page.get_by_role(
        "button", name=f"View source transactions for {asset['name']}"
    ).click()
    contributing = page.get_by_role("list", name="Contributing transactions")
    await (
        contributing.get_by_role("button")
        .filter(has_text="PayNow from ALVIN GOH")
        .click()
    )
    await (
        page.get_by_role("list", name="Lineage path")
        .get_by_role("link", name=f"{pdf.name} ↗")
        .click()
    )

    await expect(page).to_have_url(
        re.compile(f"/statements/{statement_id}$"), timeout=15000
    )
    preview = page.locator('iframe[title="Statement PDF preview"]')
    await expect(preview).to_be_visible(timeout=20000)
    async with page.expect_download() as download:
        await page.get_by_test_id("pdf-download-link").click()
    assert Path(await (await download.value).path()).read_bytes() == pdf.read_bytes()


@pytest.mark.uc("UC-17")
@pytest.mark.e2e
@pytest.mark.no_ledger_journey(
    reason="Asks the assistant about a statement row under review; nothing stays in the books"
)
async def test_question_about_a_statement_row_survives_a_broken_assistant_stream(
    authenticated_page_unique: Page, tmp_path: Path, record_property
) -> None:
    """Row on the statement page -> assistant with that row's facts -> two broken answers -> the same question, answered."""
    page = authenticated_page_unique
    await assert_pinned_via_page(page, record_property)
    statement_id, _ = await _upload_gxs_pdf(page, tmp_path, "gxs-assistant.pdf")
    # A row is asked about from the review table, which a statement has while it waits.
    await _take_out_of_the_books(page, statement_id)
    # The facts of the row as the fixture PDF prints them.
    question = (
        "Please analyze this transaction: 'PayNow to MERCHANT HAWKER', amount: 45.60 SGD (Expense) on 2025-03-14. "
        "What is the recommended accounting category and should it be considered a personal or business expense?"
    )
    asked: list[str] = []
    page.on(
        "request",
        lambda r: asked.append(r.post_data_json["message"])
        if r.method == "POST" and r.url.endswith("/api/chat")
        else None,
    )

    await page.goto(
        get_url(f"/statements/{statement_id}"), wait_until="domcontentloaded"
    )
    row = (
        page.get_by_test_id("stage1-desktop-transaction-region")
        .get_by_role("row")
        .filter(has_text="PayNow to MERCHANT HAWKER")
    )
    await row.get_by_role("button", name="Review").click()
    await page.get_by_role("button", name="Ask AI Assistant").click()

    await expect(page).to_have_url(re.compile("/chat$"), timeout=15000)
    composer = page.get_by_placeholder(
        "Ask about spending trends, reports, or reconciliation..."
    )
    await expect(composer).to_have_value(question, timeout=15000)
    assert asked == [], "the question must wait for the user to send it"
    send = page.get_by_role("button", name="Send", exact=True)
    answers = page.get_by_test_id("chat-bubble-assistant")

    # The connection is cut before any answer arrives.
    await page.route("**/api/chat", lambda route: route.abort("connectionreset"))
    await send.click()
    await expect(answers).to_have_count(1)
    await expect(composer).to_have_value(question)
    await expect(send).to_be_enabled()

    # The server's stream breaks after half an answer.
    await page.unroute("**/api/chat")
    broken = (
        'event: delta\ndata: {"text": "Half of an"}\n\n'
        'event: error\ndata: {"error": "AI stream interrupted."}\n\n'
    )
    await page.route(
        "**/api/chat",
        lambda route: route.fulfill(
            status=200, content_type="text/event-stream", body=broken
        ),
    )
    await send.click()
    await expect(page.get_by_text("AI stream interrupted.")).to_be_visible()
    await expect(composer).to_have_value(question)

    # The next attempt goes to the real backend and its model.
    await page.unroute("**/api/chat")
    await send.click()
    await expect(answers).to_have_count(3)
    await expect(answers.last).to_contain_text(
        "deterministic local stub advisor summary", timeout=60000
    )
    await expect(composer).to_have_value("")
    assert asked == [question] * 3

    history = await page.request.get(get_url("/api/chat/history"))
    assert history.status == 200, await history.text()
    [session] = (await history.json())["sessions"]
    stored = await page.request.get(
        get_url("/api/chat/history"), params={"session_id": session["id"]}
    )
    assert stored.status == 200, await stored.text()
    [conversation] = (await stored.json())["sessions"]
    assert [m["content"] for m in conversation["messages"] if m["role"] == "user"] == [
        question
    ]
