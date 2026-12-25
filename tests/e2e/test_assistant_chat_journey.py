from __future__ import annotations

import asyncio
import calendar
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from playwright.async_api import Page, expect
from tests.fixtures.provider_review import FixtureDisposition, FixtureEnvelope

from common.testing.sse_chat import parse_chat_sse_stream

from tests.e2e._journey_helpers import (
    api_url,
    assert_pinned_via_client,
    auth_headers,
    create_account,
    create_opening_balances,
    e2e_tls_verify,
    get_json,
    get_url,
    upload_parse_and_approve_csv,
    wait_for_no_active_statement_runs,
)
from tests.e2e.assistant_answer import (
    ANSWER_TIMEOUT_SECONDS,
    EMPTY_ANSWER_FAILURE,
    OUT_OF_DATA_QUESTION,
    QUESTION,
    misstated_metrics,
    money_amounts,
    says_no_data,
    topic_claims,
)
from tests.e2e.journey_checkpoint import checkpoint

CURRENCY, OPENING, SALARY, RENT = (
    "SGD",
    Decimal("10000.00"),
    Decimal("5000.00"),
    Decimal("1500.00"),
)
CLOSING = OPENING + SALARY - RENT
CSV_HEADER = "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"
DISPOSITIONS = {
    "Salary Credit ACME": FixtureDisposition(
        "income", "INCOME", "Monthly salary credit", "SALARY"
    ),
    "Rent Payment Landlord": FixtureDisposition(
        "expense", "EXPENSE", "Monthly rent expense", "HOUSING"
    ),
}
REPORT_CITATIONS = {
    "balance_sheet.total_equity": "/reports?tab=balance-sheet",
    "income_statement.current_month": "/reports?tab=income-statement",
}


async def _ask(client: httpx.AsyncClient, question: str) -> tuple[str, dict, float]:
    started = time.monotonic()
    try:
        resp = await asyncio.wait_for(
            client.post(
                api_url("/chat"),
                json={"message": question},
                timeout=ANSWER_TIMEOUT_SECONDS,
            ),
            timeout=ANSWER_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        pytest.fail(
            f"the assistant gave no full answer within {ANSWER_TIMEOUT_SECONDS} s: {question!r}"
        )
    seconds = round(time.monotonic() - started, 1)
    assert resp.status_code == 200, EMPTY_ANSWER_FAILURE.format(
        seconds=seconds, question=question
    )
    parsed = parse_chat_sse_stream(resp.text, resp.headers)
    assert parsed.text.strip(), EMPTY_ANSWER_FAILURE.format(
        seconds=seconds, question=question
    )
    assert parsed.advisor_metadata is not None, (
        f"the answer has no X-Advisor-Metadata header or SSE metadata: {resp.text}"
    )
    return parsed.text, parsed.advisor_metadata, seconds


@pytest.mark.e2e
@pytest.mark.tier3
@pytest.mark.critical
@pytest.mark.llm
async def test_assistant_answers_from_the_data_of_the_user(
    authenticated_page_unique: Page, record_property
) -> None:
    page = authenticated_page_unique
    async with httpx.AsyncClient(
        headers=await auth_headers(page),
        verify=e2e_tls_verify(),
        timeout=120.0,
    ) as client:
        health = await assert_pinned_via_client(
            client, record_property, reason="the assistant chat proof"
        )
        today = datetime.fromisoformat(health["timestamp"]).date()
        month_start = today.replace(day=1)
        month_end = month_start.replace(
            day=calendar.monthrange(month_start.year, month_start.month)[1]
        )
        record_property("server_today", today.isoformat())

        account_id = await create_account(
            client, "Assistant Journey Savings", currency=CURRENCY
        )
        await create_opening_balances(
            client,
            entry_date=(month_start - timedelta(days=1)).isoformat(),
            balances={account_id: str(OPENING)},
            currency=CURRENCY,
            memo="Opening cash before the assistant journey statement",
        )
        rows = (("Salary Credit ACME", SALARY), ("Rent Payment Landlord", -RENT))
        csv_text = "\n".join(
            [
                CSV_HEADER,
                *(
                    f"{CURRENCY},{month_start},{month_end},{OPENING},{CLOSING},{month_start},{d},{a}"
                    for d, a in rows
                ),
                "",
            ]
        )
        statement_id, _ = await upload_parse_and_approve_csv(
            client,
            filename=f"assistant_{uuid.uuid4().hex[:6]}.csv",
            csv_bytes=csv_text.encode("utf-8"),
            institution="Assistant Journey Bank",
            account_id=account_id,
            dispositions=DISPOSITIONS,
            expected_txns=len(rows),
            envelope=FixtureEnvelope(
                currency=CURRENCY,
                period_start=month_start,
                period_end=month_end,
                opening_balance=OPENING,
                closing_balance=CLOSING,
                rationale="The generated CSV declares these source facts.",
            ),
        )
        # The totals and the answer are read once the model has said what the payers are.
        await wait_for_no_active_statement_runs(client, statement_id, timeout_seconds=240)

        bs = await get_json(
            client,
            "/reports/balance-sheet",
            as_of_date=today.isoformat(),
            currency=CURRENCY,
        )
        inc = await get_json(
            client,
            "/reports/income-statement",
            start_date=month_start.isoformat(),
            end_date=today.isoformat(),
            currency=CURRENCY,
        )
        oracle = {
            "net_worth": Decimal(str(bs["total_assets"]))
            - Decimal(str(bs["total_liabilities"])),
            "income": Decimal(str(inc["total_income"])),
            "expenses": Decimal(str(inc["total_expenses"])),
        }
        assert oracle == {"net_worth": CLOSING, "income": SALARY, "expenses": RENT}

        answer, metadata, seconds = await _ask(client, QUESTION)
        record_property("assistant_answer_seconds", seconds)
        record_property(
            "assistant_citations",
            ",".join(c.get("source_ref", "") for c in metadata.get("citations", [])),
        )
        assert (
            datetime.fromisoformat(
                (await get_json(client, "/health"))["timestamp"]
            ).date()
            == today
        )
        assert not (misstated := misstated_metrics(answer, oracle)), (
            f"expected {oracle}, found {misstated}. Answer: {answer[:1200]}"
        )
        cited = {
            c.get("source_ref"): c
            for c in metadata.get("citations", [])
            if isinstance(c, dict)
        }
        for source_ref, href in REPORT_CITATIONS.items():
            citation = cited.get(source_ref)
            assert (
                citation
                and citation.get("href") == href
                and citation.get("confidence_tier") != "UNAVAILABLE"
            )

        refusal, _, refusal_seconds = await _ask(client, OUT_OF_DATA_QUESTION)
        record_property("out_of_data_answer_seconds", refusal_seconds)
        assert says_no_data(refusal) and not topic_claims(refusal)
        invented = money_amounts(refusal) - {
            Decimal("0"),
            OPENING,
            SALARY,
            RENT,
            CLOSING,
            SALARY - RENT,
        }
        assert not invented, f"invented amounts {sorted(invented)}: {refusal[:1200]}"

    # Verify UC-17 contextual handoff via sessionStorage pending prompt before /chat renders.
    await page.goto(get_url("/statements"), wait_until="domcontentloaded")
    await page.evaluate(
        "(prompt) => sessionStorage.setItem('ai_chat_pending_prompt', prompt)",
        QUESTION,
    )
    await page.goto(get_url("/chat"), wait_until="domcontentloaded")
    await expect(page.get_by_text("Loading chat history...")).to_be_hidden(
        timeout=15000
    )
    assert (
        await page.evaluate("() => sessionStorage.getItem('ai_chat_pending_prompt')")
        is None
    )
    textarea = page.locator("textarea").first
    await expect(textarea).to_be_visible(timeout=15000)
    await expect(textarea).to_have_value(QUESTION, timeout=10000)
    assistant_bubbles = page.get_by_test_id("chat-bubble-assistant")
    before_count = await assistant_bubbles.count()
    send_btn = page.get_by_role("button", name="Send", exact=True)
    await expect(send_btn).to_be_enabled(timeout=10000)
    async with page.expect_response(
        lambda r: "/api/chat" in r.url and r.request.method == "POST",
        timeout=ANSWER_TIMEOUT_SECONDS * 1000,
    ) as chat_resp:
        await send_btn.click()
    assert (await chat_resp.value).status == 200
    await expect(assistant_bubbles).to_have_count(
        before_count + 1, timeout=ANSWER_TIMEOUT_SECONDS * 1000
    )
    await expect(assistant_bubbles.last.get_by_text("Streaming...")).to_be_hidden(
        timeout=ANSWER_TIMEOUT_SECONDS * 1000
    )
    rendered_answer = (await assistant_bubbles.last.inner_text()).strip()
    assert rendered_answer and not misstated_metrics(rendered_answer, oracle), (
        f"browser /chat answer misstated {oracle}: {rendered_answer[:1200]}"
    )
    checkpoint(record_property, "UC-17", "UC-50")
