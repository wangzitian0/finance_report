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


@pytest.mark.parametrize(
    "error",
    [
        ExtractionError("model failed"),
        ValueError("v"),
        KeyError("k"),
        TypeError("t"),
        AttributeError("a"),
        ArithmeticError("n"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_extraction_later_pass_failure_keeps_the_kept_pass_and_says_so(error, caplog):
    """A failed model call or a reading of the wrong shape in a later pass keeps the earlier pass, and the log says that the loop ended on a failure."""
    caplog.set_level("INFO")
    first = _bank("12.50")
    result, mock = await _run([first, error])
    assert result is first and mock.await_count == 2
    records = [record for record in caplog.records if "keeping the best pass" in record.getMessage()]
    assert len(records) == 1
    assert records[0].ended_on_failure is True and records[0].failed_pass == type(error).__name__


async def test_extraction_log_says_ended_on_failure_only_when_the_last_pass_failed(caplog):
    """Review of #3202: a failed pass 2 followed by a completed pass 3 is not a loop that ended on a failure."""
    caplog.set_level("INFO")
    result, mock = await _run([_bank("12.50"), ExtractionError("model failed"), _bank("4.00")], max_attempts=3)
    assert mock.await_count == 3 and result["transactions"][0]["amount"] == "96.00"
    records = [record for record in caplog.records if "keeping the best pass" in record.getMessage()]
    assert len(records) == 1 and records[0].ended_on_failure is False and records[0].failed_pass is None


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


async def test_extraction_later_pass_is_not_started_when_the_parse_has_no_time_left():
    """The margin before the deadline is kept for what follows the loop: no later pass starts inside it."""
    kept, calls, elapsed = await _run_with_parse_time_left(5, margin=10)
    assert (kept, calls) == (True, 1) and elapsed < 3


async def test_extraction_without_a_parse_deadline_does_not_bound_a_later_pass():
    """Outside a supervised parse (no deadline) the loop behaves as before: a later pass runs to its own end."""
    first = _bank("12.50")
    result, mock = await _run([first, _bank("0")])
    assert result["transactions"][0]["amount"] == "100.00" and mock.await_count == 2


@pytest.mark.parametrize(
    "error",
    [RuntimeError("bug"), AssertionError("bug"), OSError("disk"), NameError("bug"), ImportError("bug")],
    ids=lambda error: type(error).__name__,
)
async def test_extraction_later_pass_bug_ends_the_loop_with_its_error(error):
    """An error of another class is a bug: it does not hide behind the kept pass."""
    with pytest.raises(type(error), match="bug|disk"):
        await _run([_bank("12.50"), error])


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


def test_extraction_merge_and_balance_evaluable():
    merged = merge_paged_extractions(
        [
            {"account_last4": "21001", "transactions": [{"amount": "1.00"}]},
            {"account_last4": "XXXX-XXXXX3-81001", "transactions": [{"amount": "2.00"}]},
        ]
    )
    with pytest.raises(ValueError, match="Multiple accounts"):
        merge_paged_extractions([{"account_last4": "1234"}, {"account_last4": "5678"}])
    assert (
        len(merged["transactions"]),
        balance_is_evaluable("0.00", "100.00", None),
        balance_is_evaluable(None, None, [{"currency": "SGD"}]),
        balance_is_evaluable("0.00", None, None),
        balance_is_evaluable(None, None, None),
    ) == (2, True, True, False, False)


def test_extraction_3039_prefect_worker_poll_interval_is_bounded():
    """#3039: Worker entrypoint bounds Prefect poll wait <= 2s and keeps worker concurrency limit."""
    from pathlib import Path

    script = (Path(__file__).resolve().parents[2] / "scripts" / "prefect_worker_entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "PREFECT_WORKER_QUERY_SECONDS" in script
    assert "--prefetch-seconds" in script
    assert "--limit" in script
    assert "PREFECT_WORKER_CONCURRENCY_LIMIT:-2" in script


def test_extraction_page_checkpoints_and_targeted_prompts_include_rules():
    from src.extraction.base.paged_extraction import build_page_checkpoints_prompt, build_targeted_page_prompt

    cp = build_page_checkpoints_prompt("BASE", page_numbers=[1, 2, 3, 4], total_pages=4)
    tp = build_targeted_page_prompt(
        "BASE",
        page_numbers=[3],
        total_pages=4,
        discrepancy_reason="Page 3 mismatch",
        has_context_page=True,
    )
    assert "PAGE CHECKPOINTS CALIBER ONLY" in cp and "page_checkpoints" in cp
    assert "TARGETED PAGE VERIFICATION" in tp and "Page 3 mismatch" in tp and "FIRST image is page 1" in tp


async def test_extraction_media_batches_run_bounded_parallel_with_accurate_page_ranges():
    import asyncio
    import re

    service = ExtractionService()
    batches = [
        [{"type": "text", "text": f"[Page {i}]\nx"} for i in range(1, 16)],
        [{"type": "text", "text": "[Page 16]\nx"}],
        [{"type": "text", "text": "[Page 17]\nx"}],
        [{"type": "text", "text": "[Page 18]\nx"}],
        [{"type": "text", "text": "[Page 19]\nx"}],
    ]
    in_flight = 0
    max_in_flight = 0
    seen_ranges: list[tuple[int, int]] = []

    async def fake_extract(*, messages, model, seed_override, user_id):
        nonlocal in_flight, max_in_flight
        prompt_text = messages[0]["content"][0]["text"]
        if "PAGE CHECKPOINTS CALIBER ONLY" in prompt_text:
            return {"page_checkpoints": []}
        if "PARTIAL DOCUMENT" in prompt_text:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            match = re.search(r"pages (\d+)-(\d+) of a (\d+)-page", prompt_text)
            assert match is not None
            seen_ranges.append((int(match.group(1)), int(match.group(2))))
            await asyncio.sleep(0.02)
            in_flight -= 1
            return {
                "institution": "DBS",
                "currency": "SGD",
                "transactions": [{"date": "2026-01-10", "amount": "1.00", "direction": "IN", "currency": "SGD"}],
            }
        return {"institution": "DBS", "currency": "SGD", "opening_balance": "0.00", "closing_balance": "5.00"}

    with patch.object(service, "_extract_json_with_model", side_effect=fake_extract):
        merged, meta_agreed = await service._extract_json_from_media_batches(
            media_batches=batches,
            model="test-model",
            prompt="extract",
            seed_override=None,
            user_id=None,
        )

    assert meta_agreed is True
    assert len(merged["transactions"]) == 5
    assert 1 < max_in_flight <= 3
    assert sorted(seen_ranges) == [(1, 15), (16, 16), (17, 17), (18, 18), (19, 19)]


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


async def test_extraction_duplicate_currency_triggers_pass2_accounts_feedback():
    """DuplicateCurrencyError in Pass 1 retries Pass 2 with 'accounts' feedback before rejecting."""
    service = ExtractionService()
    seen_feedback: list[str] = []
    pass1_dup = {
        "institution": "Carson Bank",
        "currency": "USD",
        "period_start": "2019-07-01",
        "period_end": "2019-07-31",
        "opening_balance": "3005.93",
        "closing_balance": "6682.22",
        "balances": [
            {"currency": "USD", "opening": "3005.93", "closing": "6682.22"},
            {"currency": "USD", "opening": "926.18", "closing": "913.01"},
        ],
        "transactions": [{"date": "2019-07-01", "amount": "100.00", "direction": "IN", "currency": "USD"}],
    }
    pass2_split = {
        "institution": "Carson Bank",
        "period_start": "2019-07-01",
        "period_end": "2019-07-31",
        "accounts": [
            {
                "account_last4": "6547",
                "currency": "USD",
                "opening_balance": "3005.93",
                "closing_balance": "6682.22",
                "transactions": [{"date": "2019-07-31", "amount": "3676.29", "direction": "IN", "currency": "USD"}],
            },
            {
                "account_last4": "3216",
                "currency": "USD",
                "opening_balance": "926.18",
                "closing_balance": "913.01",
                "transactions": [{"date": "2019-07-22", "amount": "13.17", "direction": "OUT", "currency": "USD"}],
            },
        ],
    }

    async def fake_with_meta(**kwargs):
        seen_feedback.append(str(kwargs.get("feedback") or ""))
        return (pass1_dup if len(seen_feedback) == 1 else pass2_split), None

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=fake_with_meta),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4", filename="carson.pdf"),
            institution="Carson Bank",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 2
    assert len(seen_feedback) == 2 and '"accounts"' in seen_feedback[1]


def test_extraction_paged_merge_unnests_nested_accounts_across_batches():
    """Batch parts carrying nested accounts[] trigger MultipleAccountsError and merge cleanly per sub-account."""
    from src.extraction.base.paged_extraction import MultipleAccountsError, split_paged_extractions_by_account

    parts = [
        {
            "institution": "Carson Bank",
            "period_start": "2019-07-01",
            "period_end": "2019-07-31",
            "accounts": [
                {
                    "account_last4": "6547",
                    "currency": "USD",
                    "opening_balance": "3005.93",
                    "closing_balance": "6682.22",
                    "transactions": [{"date": "2019-07-01", "amount": "10.00", "direction": "IN"}],
                },
                {
                    "account_last4": "3216",
                    "currency": "USD",
                    "opening_balance": "926.18",
                    "closing_balance": "913.01",
                    "transactions": [{"date": "2019-07-22", "amount": "13.17", "direction": "OUT"}],
                },
            ],
        },
        {
            "institution": "Carson Bank",
            "account_last4": "6547",
            "currency": "USD",
            "transactions": [{"date": "2019-07-15", "amount": "20.00", "direction": "IN"}],
        },
    ]
    with pytest.raises(MultipleAccountsError):
        merge_paged_extractions(parts)
    accounts = split_paged_extractions_by_account(parts)
    by_last4 = {a["account_last4"]: a for a in accounts}
    assert set(by_last4) == {"6547", "3216"}
    assert len(by_last4["6547"]["transactions"]) == 2
    assert len(by_last4["3216"]["transactions"]) == 1


async def test_extraction_cancelled_error_preserves_partial_diagnostics():
    """Wall-clock CancelledError preserves partial modality, pass durations, and balance_gap."""
    import asyncio

    service = ExtractionService()
    service.api_key = "test-key"
    attempt_num = 0

    async def pass1_then_cancel(**kwargs):
        nonlocal attempt_num
        attempt_num += 1
        service._active_modality = "pdf_vision"
        service._active_page_count = 6
        service._active_batch_count = 1
        if attempt_num == 1:
            service._active_pass_durations_ms.append(42000)
            return _bank("12.50"), None
        raise asyncio.CancelledError

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=pass1_then_cancel),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service.extract_document_slices(
                DocumentSource.resolve(path=None, content=b"%PDF-1.4", filename="slow.pdf"),
                institution="DBS",
                user_id=__import__("uuid").uuid4(),
                file_type="pdf",
            )
    assert service.last_run_diagnostics is not None
    assert service.last_run_diagnostics["modality"] == "pdf_vision"
    assert service.last_run_diagnostics["page_count"] == 6
    assert service.last_run_diagnostics["batch_count"] == 1
    assert service.last_run_diagnostics["pass_durations_ms"] == [42000]
    assert service.last_run_diagnostics["balance_gap"] == "12.50"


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


async def test_extraction_brokerage_retries_preserves_best_verdict_and_wall_clock_retries():
    """#2964: Brokerage retries on failure, keeps best caliber verdict, and wall-clock timeout raises retryable."""
    from src.extraction.base.caliber_reconciler import CaliberObservation, CaliberReconciliationVerdict
    from src.extraction.base.result import ExtractionCaliber
    from src.extraction.base.types import RetryableStatementIngestionError
    from src.extraction.extension.statement_parsing_supervisor import ParseWallClockTimeoutError

    service = ExtractionService()
    good_verdict = CaliberReconciliationVerdict(
        agreed=True,
        calibers_checked=(ExtractionCaliber.HEADER_SUMMARY, ExtractionCaliber.LINE_ITEMS),
        header_closing_match=True,
        header_vs_rows_meta_match=True,
        checkpoint_breaks=(),
        chain_break_index=None,
        discrepancy_pages=(),
        review_reasons=(),
    )
    bad_verdict = CaliberReconciliationVerdict(
        agreed=False,
        calibers_checked=(ExtractionCaliber.HEADER_SUMMARY, ExtractionCaliber.LINE_ITEMS),
        header_closing_match=False,
        header_vs_rows_meta_match=False,
        checkpoint_breaks=(),
        chain_break_index=0,
        discrepancy_pages=(1,),
        review_reasons=("Disagreed",),
    )

    attempt = 0

    async def fake_with_meta(**kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            service.last_caliber_observations = [
                CaliberObservation(caliber=ExtractionCaliber.LINE_ITEMS, payload=_bank("2.00"), page_numbers=(1,))
            ]
            service.last_caliber_verdict = good_verdict
            return {**_bank("2.00"), "institution": "IBKR"}, True
        service.last_caliber_observations = [
            CaliberObservation(caliber=ExtractionCaliber.LINE_ITEMS, payload=_bank("20.00"), page_numbers=(1,))
        ]
        service.last_caliber_verdict = bad_verdict
        return {**_bank("20.00"), "institution": "IBKR"}, False

    with (
        patch.object(settings, "ai_extract_max_attempts", 2),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=fake_with_meta),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4", filename="ibkr_cash.pdf"),
            institution="IBKR",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert attempt == 2
    assert slices[0].payload["transactions"][0]["amount"] == "98.00"
    assert service.last_caliber_verdict is good_verdict
    assert issubclass(ParseWallClockTimeoutError, ExtractionError)
    assert not issubclass(ParseWallClockTimeoutError, RetryableStatementIngestionError)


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
    from src.extraction.extension.service import _ESCALATE_THINKING_CV, _ESCALATED_PAGE_BUDGET_CV, _RETRY_ESCALATE_CV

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


def test_split_paged_extractions_preserves_different_currency_balanceless_subaccount():
    """Different-currency sub-accounts must stay separate even when only one sub-account declares balances."""
    from src.extraction.base.paged_extraction import split_paged_extractions_by_account

    multiccy_parts = [
        {
            "institution": "Silk Road Banking",
            "account_last4": "0838",
            "currency": "HKD",
            "opening_balance": "42580.00",
            "closing_balance": "18364.12",
            "transactions": [
                {"date": "2025-09-01", "amount": "153.01", "direction": "OUT", "currency": "HKD"},
            ],
        },
        {
            "account_last4": "0002",
            "currency": "USD",
            "transactions": [
                {"date": "2025-09-20", "amount": "181.04", "direction": "OUT", "currency": "USD"},
            ],
        },
    ]
    split = {a["account_last4"]: a for a in split_paged_extractions_by_account(multiccy_parts)}
    assert set(split) == {"0838", "0002"}
    assert split["0838"]["currency"] == "HKD"
    assert split["0002"]["currency"] == "USD"
    assert len(split["0002"]["transactions"]) == 1


async def test_single_batch_merge_rescues_null_meta_balances_and_splits_multi_account():
    """Single-batch calibers preserve rows balances when meta is null and split distinct account_last4 slices."""
    service = ExtractionService()

    # Case 1: clean_meta has null opening/closing/balances while rows caliber extracted them -> preserved.
    meta_null = {
        "institution": "Silk Road Banking",
        "account_last4": "0838",
        "currency": "HKD",
        "period_start": "2025-09-01",
        "period_end": "2025-09-30",
        "opening_balance": None,
        "closing_balance": None,
    }
    rows_with_bal = {
        "opening_balance": "42580.00",
        "closing_balance": "42426.99",
        "balances": [{"currency": "HKD", "opening": "42580.00", "closing": "42426.99"}],
        "transactions": [
            {"date": "2025-09-01", "amount": "153.01", "direction": "OUT", "currency": "HKD"},
        ],
    }

    responses_case1 = [meta_null, rows_with_bal]
    with patch.object(service, "_extract_json_with_model", side_effect=lambda **_kw: responses_case1.pop(0)):
        merged1, _ = await service._extract_json_from_media_batches(
            media_batches=[[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]],
            model="glm-5.3-flash",
            prompt="BASE",
            seed_override=None,
            user_id=None,
            split_single_batch=True,
        )
    assert merged1["opening_balance"] == "42580.00"
    assert merged1["closing_balance"] == "42426.99"

    # Case 2: clean_meta has non-empty balances -> takes precedence; distinct account_last4 -> splits into accounts.
    meta_multi = {
        "institution": "Silk Road Banking",
        "account_last4": "0838",
        "currency": "HKD",
        "period_start": "2025-09-01",
        "period_end": "2025-09-30",
        "opening_balance": "42580.00",
        "closing_balance": "42426.99",
    }
    rows_multi = {
        "account_last4": "0002",
        "currency": "USD",
        "opening_balance": "9999.00",
        "closing_balance": "9817.96",
        "transactions": [
            {"date": "2025-09-20", "amount": "181.04", "direction": "OUT", "currency": "USD"},
        ],
    }
    responses_case2 = [meta_multi, rows_multi]
    with patch.object(service, "_extract_json_with_model", side_effect=lambda **_kw: responses_case2.pop(0)):
        merged2, _ = await service._extract_json_from_media_batches(
            media_batches=[[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]],
            model="glm-5.3-flash",
            prompt="BASE",
            seed_override=None,
            user_id=None,
            split_single_batch=True,
        )
    assert "accounts" in merged2
    by_last4 = {acc["account_last4"]: acc for acc in merged2["accounts"]}
    assert set(by_last4) == {"0838", "0002"}
    assert by_last4["0838"]["opening_balance"] == "42580.00"


def test_split_multi_account_extraction_falls_back_when_partial_balances_have_none():
    """Slice 0 inherits top-level balances when partial balances entry has None opening or closing."""
    from src.extraction.base.validation import split_multi_account_extraction

    slices = split_multi_account_extraction(
        {
            "institution": "Silk Road Banking",
            "currency": "HKD",
            "period_start": "2025-09-01",
            "period_end": "2025-09-30",
            "opening_balance": "42580.00",
            "closing_balance": "42426.99",
            "balances": [{"currency": "HKD", "opening": None, "closing": "42426.99"}],
            "transactions": [
                {"date": "2025-09-01", "amount": "153.01", "direction": "OUT", "currency": "HKD"},
                {"date": "2025-09-20", "amount": "181.04", "direction": "OUT", "currency": "USD"},
            ],
        }
    )
    assert len(slices) == 2
    assert slices[0].payload["currency"] == "HKD"
    assert slices[0].payload["opening_balance"] == "42580.00"
    assert slices[0].payload["closing_balance"] == "42426.99"


def test_multipage_batching_bounds_wall_clock_and_meta_pages():
    """Verify PDF batch cap (3p), supervisor wall clock (300s), and head+last meta page selection."""
    import fitz

    from src.extraction.extension._media import _PdfVisionBatchSequence
    from src.extraction.extension.statement_parsing_supervisor import PARSING_MAX_WALL_CLOCK_SECONDS

    assert ExtractionService.PDF_VISION_MAX_PAGES == 3
    assert PARSING_MAX_WALL_CLOCK_SECONDS == 300

    doc = fitz.open()
    for page_no in range(1, 6):
        page = doc.new_page()
        page.insert_text((72, 72), f"Page {page_no}")
    pdf_bytes = doc.tobytes()
    doc.close()

    service = ExtractionService()
    seq = _PdfVisionBatchSequence(
        owner=service,
        file_content=pdf_bytes,
        page_count=5,
        batch_size=service.PDF_VISION_MAX_PAGES,
    )
    meta_pages, meta_page_numbers = seq.pop_head_tail_meta_pages()
    assert len(seq) == 2
    assert meta_page_numbers == [1, 2, 3, 5]
    assert len(meta_pages) == 4
    assert seq._cached_batch_index == 0
    assert seq._cached_batch is not None and len(seq._cached_batch) == 3


def _scan(pages: int, *, noise: bool = False, size: tuple[int, int] = (595, 842)) -> bytes:
    """A PDF whose pages are pictures of paper."""
    import random

    import fitz

    with fitz.open() as doc:
        for number in range(pages):
            pixels = random.Random(number).randbytes(400 * 500 * 3) if noise else bytes([255]) * (400 * 500 * 3)
            page = doc.new_page(width=size[0], height=size[1])
            page.insert_image(page.rect, pixmap=fitz.Pixmap(fitz.csRGB, 400, 500, pixels, False))
        return doc.tobytes()


def _rendered_width(payload: dict) -> int:
    import base64

    import fitz

    return fitz.Pixmap(base64.b64decode(payload["image_url"]["url"].split(",", 1)[1])).width


def test_a_scanned_page_is_read_sharper_than_a_digital_one():
    """At the scale of a digital page the model misreads digits of small print on a scan."""
    import fitz

    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), "A page that the bank's system made")
        digital = doc.tobytes()

    service = ExtractionService()
    [[digital_page]] = list(service._render_pdf_pages_as_image_payload_batches(digital))
    [[scanned_page]] = list(service._render_pdf_pages_as_image_payload_batches(_scan(1)))
    [[photo]] = list(service._render_pdf_pages_as_image_payload_batches(_scan(1, size=(1500, 2000))))
    assert [_rendered_width(page) for page in (digital_page, scanned_page, photo)] == [952, 1488, 2400]


def test_a_long_noisy_scan_stays_within_the_memory_bound():
    service = ExtractionService()
    service.PDF_VISION_MAX_TOTAL_IMAGE_BYTES = 6_000_000
    batches = service._render_pdf_pages_as_image_payload_batches(_scan(7, noise=True))
    meta_pages, _ = batches.pop_head_tail_meta_pages()
    assert [len(meta_pages), *(len(batch) for batch in batches)] == [4, 3, 3, 1]


async def test_multibatch_extraction_caps_in_flight_calls_to_two():
    """Multi-batch PDF vision extraction bounds concurrent model calls to <=2 even with checkpoints enabled."""
    import asyncio

    service = ExtractionService()
    active = 0
    max_active = 0
    total_calls = 0

    async def fake_extract(*, messages, model, seed_override=None, user_id=None, escalate=None):
        nonlocal active, max_active, total_calls
        active += 1
        max_active = max(max_active, active)
        total_calls += 1
        try:
            await asyncio.sleep(0.02)
            text = str(messages[-1]["content"][0]["text"])
            if "page_checkpoints" in text:
                return {"page_checkpoints": []}
            if "transactions" in text or "Extract transactions" in text or "Part " in text:
                return {
                    "institution": "Silk Road Banking",
                    "account_last4": "0838",
                    "currency": "HKD",
                    "transactions": [{"date": "2025-09-01", "amount": "10.00", "direction": "OUT", "currency": "HKD"}],
                }
            return {
                "institution": "Silk Road Banking",
                "account_last4": "0838",
                "currency": "HKD",
                "period_start": "2025-09-01",
                "period_end": "2025-09-30",
                "opening_balance": "100.00",
                "closing_balance": "80.00",
            }
        finally:
            active -= 1

    batches = [
        [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}} for _ in range(3)],
        [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}} for _ in range(2)],
    ]
    with patch.object(service, "_extract_json_with_model", side_effect=fake_extract):
        merged, _ = await service._extract_json_from_media_batches(
            media_batches=batches,
            model="glm-5.3-flash",
            prompt="Extract transactions",
            seed_override=None,
            user_id=None,
            allow_multiple_accounts=False,
            split_single_batch=False,
        )
    assert total_calls == 5
    assert max_active <= 2
    assert len(merged["transactions"]) == 2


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


async def test_balanceless_multipage_pdf_stops_after_attempt_1_without_targeted_fallback():
    """Multipage PDF with continuous balance_after and unprinted header balances must stop after Attempt 1."""
    import fitz

    doc = fitz.open()
    for page_no in range(1, 7):
        page = doc.new_page()
        page.insert_text((72, 72), f"CMB Page {page_no}")
    pdf_bytes = doc.tobytes()
    doc.close()

    service = ExtractionService()
    service.api_key = "test-key"
    service.multimodal_model = "glm-5.3-flash"
    model_calls: list[str] = []

    async def fake_extract(*, messages, model, seed_override=None, user_id=None, escalate=None):
        prompt_text = str(messages[-1]["content"][0]["text"])
        model_calls.append(prompt_text[:80])
        if "DOCUMENT METADATA" in prompt_text or "HEADER & BALANCES CHECK ONLY" in prompt_text:
            return {
                "institution": "CMB",
                "account_last4": "7788",
                "currency": "CNY",
                "period_start": "2025-02-01",
                "period_end": "2025-02-28",
                "opening_balance": None,
                "closing_balance": None,
                "transactions": [],
            }
        if "PAGE CHECKPOINTS CALIBER ONLY" in prompt_text:
            if "pages 1, 2, 3" in prompt_text:
                return {
                    "page_checkpoints": [
                        {"page": 1, "opening_balance": None, "carried_forward_balance": None, "row_count": 1},
                        {"page": 2, "opening_balance": None, "carried_forward_balance": None, "row_count": 1},
                        {"page": 3, "opening_balance": None, "carried_forward_balance": None, "row_count": 1},
                    ]
                }
            return {
                "page_checkpoints": [
                    {"page": 4, "opening_balance": None, "carried_forward_balance": None, "row_count": 1},
                    {"page": 5, "opening_balance": None, "carried_forward_balance": None, "row_count": 1},
                    {"page": 6, "opening_balance": None, "carried_forward_balance": None, "row_count": 1},
                ]
            }
        if "PARTIAL DOCUMENT (1/2):" in prompt_text:
            return {
                "institution": "CMB",
                "account_last4": "7788",
                "currency": "CNY",
                "opening_balance": None,
                "closing_balance": None,
                "transactions": [
                    {"page": 1, "date": "2025-02-01", "amount": "100.00", "direction": "IN", "balance_after": "200.00"},
                    {"page": 2, "date": "2025-02-02", "amount": "50.00", "direction": "OUT", "balance_after": "150.00"},
                    {"page": 3, "date": "2025-02-03", "amount": "25.00", "direction": "IN", "balance_after": "175.00"},
                ],
            }
        return {
            "institution": "CMB",
            "account_last4": "7788",
            "currency": "CNY",
            "opening_balance": None,
            "closing_balance": None,
            "transactions": [
                {"page": 4, "date": "2025-02-04", "amount": "25.00", "direction": "IN", "balance_after": "200.00"},
                {"page": 5, "date": "2025-02-05", "amount": "10.00", "direction": "OUT", "balance_after": "190.00"},
                {"page": 6, "date": "2025-02-06", "amount": "10.00", "direction": "IN", "balance_after": "200.00"},
            ],
        }

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_json_with_model", side_effect=fake_extract),
        patch.object(
            service, "_render_pdf_targeted_pages", side_effect=AssertionError("targeted fallback must not run")
        ),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=pdf_bytes, filename="cmb_statement_fixture.pdf"),
            institution="CMB",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )

    assert len(slices) == 1
    assert len(slices[0].payload["transactions"]) == 6
    assert service.last_caliber_verdict is not None
    assert service.last_caliber_verdict.agreed is False
    assert service.last_caliber_verdict.discrepancy_pages == ()
    assert len(model_calls) == 5
