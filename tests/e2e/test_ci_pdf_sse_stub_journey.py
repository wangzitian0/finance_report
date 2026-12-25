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
async def test_ci_pdf_sse_stub_preview_and_a_misread_file_says_its_difference(
    authenticated_page_unique: Page, tmp_path: Path, record_property
) -> None:
    """PR CI proof: PDF upload -> PyMuPDF -> SSE stub -> MinIO -> PdfPreviewPane blob: -> a second, wrong reading."""
    page = authenticated_page_unique
    expected = json.loads(EXPECTED_PATH.read_text())
    await assert_pinned_via_page(page, record_property)

    statement_id, _ = await _upload_gxs_pdf(page, tmp_path, "gxs-ci-stub.pdf")
    booked = await page.request.get(get_url(f"/api/statements/{statement_id}"))
    assert_statement_rows_equal((await booked.json())["transactions"], expected["events"])

    await page.goto(get_url(f"/statements/{statement_id}"), wait_until="domcontentloaded")
    preview_iframe = page.locator('iframe[title="Statement PDF preview"]')
    await expect(preview_iframe).to_be_visible(timeout=20000)
    iframe_src = await preview_iframe.get_attribute("src")
    assert iframe_src and iframe_src.startswith("blob:"), (
        f"Unexpected PDF preview src: {iframe_src!r}"
    )

    # Read it again with the note that makes the stub misread it. The file stays in the books and says so.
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
        page,
        statement_id,
        timeout_ms=60000,
        poll_ms=1000,
        target_statuses=("approved",),
        idle=True,
    )
    assert mismatched["balance_validated"] is False
    await page.reload(wait_until="domcontentloaded")
    await expect(page.get_by_test_id("statement-validation-warning")).to_contain_text(
        "Unexplained on statements", timeout=15000
    )
    await expect(page.get_by_role("button", name="Approve", exact=True)).to_have_count(0)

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
    assert Decimal(str(bs["total_assets"])) == Decimal(
        str(mismatched["closing_balance"])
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
        page, statement_id, timeout_ms=60000, poll_ms=1000, target_statuses=("approved",)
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
@pytest.mark.no_ledger_journey(reason="Asks the assistant about a row; it books nothing")
async def test_question_about_a_statement_row_survives_a_broken_assistant_stream(
    authenticated_page_unique: Page, record_property
) -> None:
    """Assistant with the facts of a row -> two broken answers -> the same question, answered."""
    page = authenticated_page_unique
    await assert_pinned_via_page(page, record_property)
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

    # What "Ask AI Assistant" on a row does: the question is handed to the chat and waits there.
    await page.goto(get_url("/settings"), wait_until="domcontentloaded")
    await page.evaluate("q => sessionStorage.setItem('ai_chat_pending_prompt', q)", question)
    await page.goto(get_url("/chat"), wait_until="domcontentloaded")


    await expect(page).to_have_url(re.compile("/chat$"), timeout=15000)
    composer = page.get_by_placeholder(
        "Ask about spending trends or reports..."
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
    broken = 'event: delta\ndata: {"text": "Half of an"}\n\nevent: error\ndata: {"error": "AI stream interrupted."}\n\n'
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
