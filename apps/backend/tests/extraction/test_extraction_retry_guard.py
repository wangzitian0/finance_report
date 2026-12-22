"""Re-extract loop and page-batch merge (#2983, #2960)."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from src.config import settings
from src.extraction import DocumentSource
from src.extraction.base.paged_extraction import merge_paged_extractions
from src.extraction.base.validation import balance_is_evaluable
from src.extraction.extension import service as extraction_service
from src.extraction.extension._base import PARSE_DEADLINE_CV
from src.extraction.extension.service import ExtractionError, ExtractionService

pytestmark = pytest.mark.no_db


def _bank(diff: str = "0") -> dict:
    amount = Decimal("100.00") - Decimal(diff)
    return {
        "institution": "DBS",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "0.00",
        "closing_balance": "100.00",
        "currency": "SGD",
        "transactions": [{"date": "2025-01-10", "amount": f"{amount:.2f}", "direction": "IN", "currency": "SGD"}],
    }


def _no_printed_balance() -> dict:
    return {**_bank("0"), "opening_balance": None, "closing_balance": None}


async def _run(attempts: list, *, max_attempts: int = 2):
    service, mock = ExtractionService(), AsyncMock(side_effect=attempts)
    with (
        patch.object(settings, "ai_extract_max_attempts", max_attempts),
        patch.object(settings, "ai_json_seed", 42),
        patch.object(service, "extract_financial_data", mock),
    ):
        slices, _ = await service._extract_with_balance_retry(
            file_content=b"x", institution=None, file_type="pdf", file_url=None, filename="s.pdf"
        )
        return slices[0].payload, mock


async def _run_with_parse_time_left(seconds: float, *, margin: float = 0.0):
    """Run the loop on a first pass with a balance gap and a later pass that never returns, `seconds` before the parse is killed."""
    first, calls = _bank("12.50"), []

    async def passes(**_kwargs):
        calls.append(1)
        if len(calls) == 1:
            return first
        await asyncio.sleep(3600)

    service = ExtractionService()
    token = PARSE_DEADLINE_CV.set(time.monotonic() + seconds)
    started = time.monotonic()
    try:
        with (
            patch.object(settings, "ai_extract_max_attempts", 3),
            patch.object(extraction_service, "_PARSE_DEADLINE_MARGIN_SECONDS", margin),
            patch.object(service, "extract_financial_data", passes),
        ):
            slices, _ = await asyncio.wait_for(
                service._extract_with_balance_retry(
                    file_content=b"x", institution=None, file_type="pdf", file_url=None, filename="s.pdf"
                ),
                timeout=10,
            )
    finally:
        PARSE_DEADLINE_CV.reset(token)
    return slices[0].payload is first, len(calls), time.monotonic() - started


async def test_extraction_later_pass_that_outlives_the_parse_deadline_is_dropped_and_the_first_pass_stands(caplog):
    """#3477: the supervisor kills the whole parse at its deadline; a later pass that is still running then loses the kept pass."""
    caplog.set_level("INFO")
    kept, calls, elapsed = await _run_with_parse_time_left(0.3)
    assert (kept, calls) == (True, 2) and elapsed < 3
    records = [record for record in caplog.records if "keeping the best pass" in record.getMessage()]
    assert len(records) == 1 and records[0].ended_on_failure is True and records[0].failed_pass == "TimeoutError"


async def test_extraction_retry_guard_cases():
    first = _bank("12.50")
    res1, m1 = await _run([first, ValueError("Multiple accounts in one extraction require separate source review")])
    with pytest.raises(ValueError, match="Duplicate currency"):
        await _run(
            [ValueError("Duplicate currency in balances: EUR"), ValueError("Duplicate currency in balances: EUR")]
        )

    only = _no_printed_balance()
    res2, m2 = await _run([only, _bank("0")])
    good = _bank("0")
    res3, m3 = await _run([_bank("12.50"), good])
    res4, m4 = await _run([first, _no_printed_balance()])
    assert (
        res1 is first,
        m1.await_count,
        res2 is only,
        m2.await_count,
        res3 is good,
        m3.await_count,
        res4 is first,
        m4.await_count,
    ) == (True, 2, True, 1, True, 2, True, 2)


async def test_extraction_vision_stops_when_second_pass_does_not_improve():
    """Non-balance retries stop when unimproved, while balance failures retry up to max_attempts."""
    service = ExtractionService()
    tampered_payload = _bank("12.50")
    missing_inst_payload = {**_bank("0"), "institution": None}
    calls: list[str] = []

    async def fake_with_meta(**kwargs):
        calls.append(str(kwargs.get("feedback") or ""))
        service._active_modality = "pdf_vision"
        service._active_page_count = 6
        service._active_batch_count = 1
        service._active_pass_durations_ms.append(120)
        return dict(tampered_payload), False

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(
            service,
            "_extract_financial_data_with_meta",
            side_effect=fake_with_meta,
        ),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4 dummy", filename="tampered.pdf"),
            institution="DBS",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 1
    assert len(calls) == 3 and "opening balance" in calls[1]
    assert service._active_modality == "pdf_vision"

    calls.clear()

    async def fake_missing_inst(**kwargs):
        calls.append(str(kwargs.get("feedback") or ""))
        return dict(missing_inst_payload), False

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(
            service,
            "_extract_financial_data_with_meta",
            side_effect=fake_missing_inst,
        ),
    ):
        await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4 dummy", filename="noinst.pdf"),
            institution=None,
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(calls) == 2


async def test_extraction_pre_model_diagnostics_flushed_even_when_cancelled():
    """PRE_MODEL diagnostics reach on_diagnostics before the first model response completes."""
    import asyncio

    service = ExtractionService()
    service.api_key = "test-key"
    flushed: list[dict] = []

    async def record_diag(diag: dict) -> None:
        flushed.append(dict(diag))

    async def stall_and_cancel(**kwargs):
        raise asyncio.CancelledError

    with (
        patch.object(
            service,
            "_build_vision_media_payload_batches",
            return_value=[[{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]],
        ),
        patch.object(service, "_extract_json_with_model", side_effect=stall_and_cancel),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service.extract_document_slices(
                DocumentSource.resolve(path=None, content=b"%PDF-1.4", filename="slow.pdf"),
                institution="DBS",
                user_id=__import__("uuid").uuid4(),
                file_type="pdf",
                on_diagnostics=record_diag,
            )
    assert len(flushed) >= 1
    assert flushed[0]["modality"] == "pdf_vision"
    assert flushed[0]["page_count"] == 1
    assert flushed[0]["batch_count"] == 1


def test_split_paged_extractions_folds_balanceless_card_and_isolates_paged_meta():
    """#2983: _is_paged_meta does not leak account 2 balances onto account 1; balanceless supplementary cards fold back."""
    from src.extraction.base.paged_extraction import split_paged_extractions_by_account

    multi_parts = [
        {
            "_is_paged_meta": True,
            "institution": "Carson Bank",
            "account_last4": "6547",
            "period_start": "2019-07-01",
            "period_end": "2019-07-31",
            "opening_balance": "3005.93",
            "closing_balance": "913.01",
        },
        {
            "account_last4": "6547",
            "currency": "USD",
            "opening_balance": "3005.93",
            "closing_balance": "3015.93",
            "transactions": [{"date": "2019-07-05", "amount": "10.00", "direction": "IN"}],
        },
        {
            "account_last4": "3216",
            "currency": "USD",
            "opening_balance": "926.18",
            "closing_balance": "913.01",
            "transactions": [{"date": "2019-07-22", "amount": "13.17", "direction": "IN"}],
        },
    ]
    split = {a["account_last4"]: a for a in split_paged_extractions_by_account(multi_parts)}
    assert (split["6547"]["closing_balance"], split["3216"]["closing_balance"]) == ("3015.93", "913.01")

    card_parts = [
        {
            "institution": "DBS Card",
            "account_last4": "1111",
            "opening_balance": "100.00",
            "closing_balance": "150.00",
            "transactions": [{"date": "2026-01-01", "amount": "30.00", "direction": "OUT"}],
        },
        {
            "account_last4": "2222",
            "transactions": [{"date": "2026-01-02", "amount": "20.00", "direction": "OUT"}],
        },
    ]
    single = split_paged_extractions_by_account(card_parts)
    assert len(single) == 1 and single[0]["account_last4"] == "1111" and len(single[0]["transactions"]) == 2


async def test_extraction_high_thinking_escalation_budget_media_jpeg_and_csv_mapping():
    """#2964: High thinking omits temperature/do_sample, respects 6-page cap, uses JPEG fallback, and maps CSV."""
    import json
    import fitz

    from src.extraction.extension.service import MAX_ESCALATED_PAGES_PER_STATEMENT

    service = ExtractionService()
    service.api_key = "test-key"
    seen_decoding: list[tuple[object, object, object]] = []

    async def fake_complete(call_site, role, content, *, model=None, decoding=None, extra_body=None, max_attempts=2):
        seen_decoding.append((decoding.thinking, decoding.temperature, extra_body))
        return json.dumps(
            {
                "institution": "DBS",
                "currency": "SGD",
                "opening_balance": "0.00",
                "closing_balance": "10.00",
                "transactions": [{"date": "2026-01-01", "amount": "10.00", "direction": "IN", "currency": "SGD"}],
            }
        )

    with patch("src.extraction.extension.service.complete_text", side_effect=fake_complete):
        await service._extract_json_with_model(
            messages=[{"role": "user", "content": "pass1"}], model="glm-5.3-flash", escalate=False
        )
        await service._extract_json_with_model(
            messages=[{"role": "user", "content": "pass2"}], model="glm-5.3-flash", escalate=True
        )
    assert seen_decoding[0] == (False, 0.0, {"do_sample": False})
    assert seen_decoding[1] == ("high", None, None)

    # Budget caps thinking="high" at MAX_ESCALATED_PAGES_PER_STATEMENT across batches
    recorded_escalations: list[bool | None] = []
    from src.extraction.extension.service import _RETRY_ESCALATE_CV, _ESCALATED_PAGE_BUDGET_CV, _ESCALATE_THINKING_CV

    async def capture_escalate(*, messages, model, seed_override, user_id):
        recorded_escalations.append(_ESCALATE_THINKING_CV.get())
        return {
            "institution": "DBS",
            "currency": "SGD",
            "opening_balance": "0.00",
            "closing_balance": "10.00",
            "transactions": [{"date": "2026-01-01", "amount": "2.00", "direction": "IN"}],
        }

    batches = [
        [{"type": "text", "text": f"[Page {i}]"} for i in range(1, 5)]
    ] * 2  # 4 + 4 pages; budget=6 -> 1st True, 2nd False
    t1 = _RETRY_ESCALATE_CV.set(True)
    t2 = _ESCALATED_PAGE_BUDGET_CV.set([MAX_ESCALATED_PAGES_PER_STATEMENT])
    try:
        with patch.object(service, "_extract_json_with_model", side_effect=capture_escalate):
            await service._extract_json_from_media_batches(
                media_batches=batches,
                model="glm-5.3-flash",
                prompt="extract",
                seed_override=None,
                user_id=None,
            )
    finally:
        _ESCALATED_PAGE_BUDGET_CV.reset(t2)
        _RETRY_ESCALATE_CV.reset(t1)
    assert True in recorded_escalations and False in recorded_escalations

    # Media JPEG fallback produces data:image/jpeg before <1.0x when raster PNG exceeds byte budget
    import random

    doc = fitz.open()
    page = doc.new_page()
    raw_pixels = random.Random(0).randbytes(240 * 240 * 3)
    raster_with_data = fitz.Pixmap(fitz.csRGB, 240, 240, raw_pixels, False)
    page.insert_image(fitz.Rect(72, 72, 472, 472), pixmap=raster_with_data)
    item, _size = service._render_pdf_page_image_payload(doc, fitz, 0, render_scale=2.5, max_page_bytes_override=15_000)
    doc.close()
    assert item["image_url"]["url"].startswith("data:image/jpeg;base64,")

    # AI CSV mapping wires reference, currency, balance_after
    csv_mapping_reply = json.dumps(
        {
            "date": "Dt",
            "description": "Memo",
            "amount": "Amt",
            "debit": None,
            "credit": None,
            "balance": "RunBal",
            "reference": "RefCode",
            "currency": "Ccy",
        }
    )
    with patch("src.llm.extension.agent.complete_text", new=AsyncMock(return_value=csv_mapping_reply)):
        txns, _, _ = await service._ai_parse_csv(
            headers=["Dt", "Memo", "Amt", "RunBal", "RefCode", "Ccy"],
            rows=[
                {
                    "Dt": "2026-01-05",
                    "Memo": "Lunch",
                    "Amt": "-12.50",
                    "RunBal": "987.50",
                    "RefCode": "R123",
                    "Ccy": "SGD",
                }
            ],
            institution="Unknown Bank",
            parse_date=lambda s: __import__("datetime").date.fromisoformat(s),
            parse_amount=lambda s: Decimal(s),
        )
    assert len(txns) == 1
    assert (txns[0]["reference"], txns[0]["currency"], txns[0]["balance_after"]) == ("R123", "SGD", "987.50")


async def test_extraction_brokerage_positions_snapshot_retry_and_caliber_disagreement():
    """#2964: Valid brokerage snapshot stops at 1 attempt; invalid position math or disagreed caliber retries."""
    from src.extraction.base.caliber_reconciler import CaliberReconciliationVerdict
    from src.extraction.base.result import ExtractionCaliber

    def _snap(*, mv: str, price: str = "100.00", qty: str = "10", total_nav: str = "1000.00"):
        return {
            "institution": "Futu",
            "period_start": "2025-06-01",
            "period_end": "2025-06-30",
            "opening_balance": "0.00",
            "closing_balance": total_nav,
            "total_nav": total_nav,
            "currency": "HKD",
            "positions": [{"symbol": "AAPL", "quantity": qty, "unit_price": price, "market_value": mv}],
            "transactions": [],
        }

    # 1) Valid brokerage position snapshot stops at Attempt 1
    svc_ok = ExtractionService()
    mock_ok = AsyncMock(side_effect=[_snap(mv="1000.00")])
    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(svc_ok, "extract_financial_data", mock_ok),
    ):
        slices, _ = await svc_ok._extract_with_balance_retry(
            file_content=b"x", institution="Futu", file_type="pdf", file_url=None, filename="futu.pdf"
        )
    assert mock_ok.await_count == 1
    assert slices[0].payload["positions"][0]["market_value"] == "1000.00"

    # 2) Invalid position math retries and picks fixed Attempt 2
    svc_bad_math = ExtractionService()
    mock_bad_math = AsyncMock(side_effect=[_snap(mv="9999.00"), _snap(mv="1000.00")])
    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(svc_bad_math, "extract_financial_data", mock_bad_math),
    ):
        slices, _ = await svc_bad_math._extract_with_balance_retry(
            file_content=b"x", institution="Futu", file_type="pdf", file_url=None, filename="futu.pdf"
        )
    assert mock_bad_math.await_count == 2
    assert slices[0].payload["positions"][0]["market_value"] == "1000.00"

    # 3) Internally consistent positions with disagreed caliber verdict triggers retry
    svc_disagree = ExtractionService()
    disagreed_verdict = CaliberReconciliationVerdict(
        agreed=False,
        calibers_checked=(ExtractionCaliber.HEADER_SUMMARY, ExtractionCaliber.LINE_ITEMS),
        header_closing_match=False,
        header_vs_rows_meta_match=True,
        checkpoint_breaks=(),
        chain_break_index=None,
        discrepancy_pages=(1,),
        review_reasons=("Header NAV disagreed",),
    )
    agreed_verdict = CaliberReconciliationVerdict(
        agreed=True,
        calibers_checked=(ExtractionCaliber.HEADER_SUMMARY, ExtractionCaliber.LINE_ITEMS),
        header_closing_match=True,
        header_vs_rows_meta_match=True,
        checkpoint_breaks=(),
        chain_break_index=None,
        discrepancy_pages=(),
        review_reasons=(),
    )
    call_idx = 0

    async def fake_meta_disagree(**_kwargs):
        nonlocal call_idx
        call_idx += 1
        svc_disagree.last_caliber_verdict = disagreed_verdict if call_idx == 1 else agreed_verdict
        return _snap(mv="1000.00"), (call_idx != 1)

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(svc_disagree, "_extract_financial_data_with_meta", side_effect=fake_meta_disagree),
    ):
        await svc_disagree._extract_with_balance_retry(
            file_content=b"x", institution="Futu", file_type="pdf", file_url=None, filename="futu.pdf"
        )
    assert call_idx == 2
    assert svc_disagree.last_caliber_verdict is agreed_verdict


def test_split_paged_extractions_propagates_nested_paged_meta_and_folds_hyphenated_continuations():
    """Nested _is_paged_meta parts must never spawn 0-row ghost slices; continuation sub-accounts fold cleanly."""
    from src.extraction.base.paged_extraction import split_paged_extractions_by_account

    parts = [
        {
            "_is_paged_meta": True,
            "institution": "Silk Road Banking",
            "period_start": "2025-09-01",
            "period_end": "2025-09-30",
            "accounts": [
                {"account_last4": "2838", "currency": "HKD", "closing_balance": "18364.12"},
                {"account_last4": "2002", "currency": "USD", "closing_balance": "1327176.63"},
            ],
        },
        {
            "accounts": [
                {
                    "account_last4": "9838",
                    "currency": "HKD",
                    "transactions": [
                        {
                            "date": "2025-09-01",
                            "amount": "153.01",
                            "direction": "OUT",
                            "currency": "HKD",
                            "balance_after": "42426.99",
                        }
                    ],
                },
                {
                    "account_last4": "9002",
                    "currency": "USD",
                    "transactions": [
                        {
                            "date": "2025-09-20",
                            "amount": "181.04",
                            "direction": "OUT",
                            "currency": "USD",
                            "balance_after": "149818.96",
                        }
                    ],
                },
            ]
        },
        {
            "account_last4": "2002",
            "currency": "USD",
            "transactions": [
                {
                    "date": "2025-09-20",
                    "amount": "303.04",
                    "direction": "IN",
                    "currency": "USD",
                    "balance_after": "150122.00",
                },
                {
                    "date": "2025-09-30",
                    "amount": "129.85",
                    "direction": "OUT",
                    "currency": "USD",
                    "balance_after": "170150.85",
                },
            ],
        },
    ]
    accounts = split_paged_extractions_by_account(parts)
    assert len(accounts) == 2
    assert accounts[0]["currency"] == "HKD"
    assert len(accounts[0]["transactions"]) == 1
    assert accounts[0]["institution"] == "Silk Road Banking"
    assert accounts[0]["period_start"] == "2025-09-01"
    assert accounts[1]["currency"] == "USD"
    assert accounts[1]["account_last4"] == "2002"
    assert len(accounts[1]["transactions"]) == 3
    assert accounts[1]["institution"] == "Silk Road Banking"
    assert accounts[1]["period_start"] == "2025-09-01"
    assert all(a.get("closing_balance") != "1327176.63" for a in accounts)

    # Single-account _is_paged_meta with misread suffix merges without MultipleAccountsError.
    single = split_paged_extractions_by_account(
        [
            {
                "_is_paged_meta": True,
                "institution": "Silk Road Banking",
                "account_last4": "2838",
                "currency": "HKD",
                "opening_balance": "100.00",
                "closing_balance": "90.00",
            },
            {
                "account_last4": "9838",
                "currency": "HKD",
                "transactions": [{"date": "2025-09-01", "amount": "10.00", "direction": "OUT", "currency": "HKD"}],
            },
        ]
    )
    assert len(single) == 1
    assert single[0]["account_last4"] == "9838"
    assert single[0]["opening_balance"] == "100.00"
    assert single[0]["closing_balance"] == "90.00"
