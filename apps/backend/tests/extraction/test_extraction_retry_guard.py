"""Re-extract loop and page-batch merge (#2983, #2960)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from src.config import settings
from src.extraction import DocumentSource
from src.extraction.base.paged_extraction import merge_paged_extractions
from src.extraction.base.validation import balance_is_evaluable
from src.extraction.extension.service import ExtractionError, ExtractionService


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
async def test_AC_extraction_later_pass_failure_keeps_the_kept_pass_and_says_so(error, caplog):
    """A failed model call or a reading of the wrong shape in a later pass keeps the earlier pass, and the log says that the loop ended on a failure."""
    first = _bank("12.50")
    result, mock = await _run([first, error])
    assert result is first and mock.await_count == 2
    messages = [record.getMessage() for record in caplog.records if "keeping the best pass" in record.getMessage()]
    assert len(messages) == 1
    assert "'ended_on_failure': True" in messages[0] and f"'failed_pass': '{type(error).__name__}'" in messages[0]


async def test_AC_extraction_log_says_ended_on_failure_only_when_the_last_pass_failed(caplog):
    """Review of #3202: a failed pass 2 followed by a completed pass 3 is not a loop that ended on a failure."""
    result, mock = await _run([_bank("12.50"), ExtractionError("model failed"), _bank("4.00")], max_attempts=3)
    assert mock.await_count == 3 and result["transactions"][0]["amount"] == "96.00"
    messages = [record.getMessage() for record in caplog.records if "keeping the best pass" in record.getMessage()]
    assert len(messages) == 1 and "'ended_on_failure': False" in messages[0] and "'failed_pass': None" in messages[0]


@pytest.mark.parametrize(
    "error",
    [RuntimeError("bug"), AssertionError("bug"), OSError("disk"), NameError("bug"), ImportError("bug")],
    ids=lambda error: type(error).__name__,
)
async def test_AC_extraction_later_pass_bug_ends_the_loop_with_its_error(error):
    """An error of another class is a bug: it does not hide behind the kept pass."""
    with pytest.raises(type(error), match="bug|disk"):
        await _run([_bank("12.50"), error])


async def test_AC_extraction_retry_guard_cases():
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


def test_AC_extraction_merge_and_balance_evaluable():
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


def test_AC_extraction_3039_prefect_worker_poll_interval_is_bounded():
    """#3039: Worker entrypoint bounds Prefect poll wait <= 2s and keeps worker concurrency limit."""
    from pathlib import Path

    script = (Path(__file__).resolve().parents[2] / "scripts" / "prefect_worker_entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "PREFECT_WORKER_QUERY_SECONDS" in script
    assert "--prefetch-seconds" in script
    assert "--limit" in script
    assert "PREFECT_WORKER_CONCURRENCY_LIMIT:-2" in script


def test_AC_extraction_text_page_batches_splits_by_pages_and_chars():
    from src.extraction.base.paged_extraction import text_page_batches

    assert text_page_batches(["p" * 10] * 16, 15, max_chars_per_call=32_000) == [
        [{"type": "text", "text": f"[Page {n}]\n" + "p" * 10} for n in range(1, 16)],
        [{"type": "text", "text": "[Page 16]\n" + "p" * 10}],
    ]
    dense_batches = text_page_batches(["d" * 14_000] * 3, 15, max_chars_per_call=32_000)
    assert [len(batch) for batch in dense_batches] == [2, 1]


async def test_AC_extraction_media_batches_run_bounded_parallel_with_accurate_page_ranges():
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


async def test_AC_extraction_complete_digital_pdf_stops_without_vision_escalation():
    """Full-page digital PDFs with verified numbers stop after Pass 2 when unimproved instead of escalating to PNG vision."""
    service = ExtractionService()
    tampered_payload = _bank("12.50")
    calls: list[bool] = []

    async def fake_with_meta(**kwargs):
        read_text = bool(kwargs.get("read_text_layer", True))
        calls.append(read_text)
        service._active_modality = "pdf_text" if read_text else "pdf_vision"
        service._active_page_count = 6
        service._active_batch_count = 1
        service._text_covers_all_pages = True
        service._active_pass_durations_ms.append(120)
        return dict(tampered_payload), None

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(
            service,
            "_extract_financial_data_with_meta",
            side_effect=fake_with_meta,
        ),
        patch(
            "src.extraction.extension.service.read_pdf_text_layer",
            return_value="Opening balance 0.00 Closing balance 100.00 Amount 87.50",
        ),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4 dummy", filename="tampered.pdf"),
            institution="DBS",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 1
    assert calls == [True, True]
    assert service._active_modality == "pdf_text"


async def test_AC_extraction_hybrid_pdf_with_blank_page_still_escalates_to_vision():
    """Hybrid PDFs where text layer misses image-only pages still escalate Pass 3 to vision OCR."""
    service = ExtractionService()
    tampered_payload = _bank("12.50")
    calls: list[bool] = []

    async def fake_with_meta(**kwargs):
        read_text = bool(kwargs.get("read_text_layer", True))
        calls.append(read_text)
        service._active_modality = "pdf_text" if read_text else "pdf_vision"
        service._active_page_count = 6
        service._active_batch_count = 1
        service._text_covers_all_pages = False
        service._active_pass_durations_ms.append(120)
        return _bank("0") if not read_text else dict(tampered_payload), None

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(
            service,
            "_extract_financial_data_with_meta",
            side_effect=fake_with_meta,
        ),
        patch(
            "src.extraction.extension.service.read_pdf_text_layer",
            return_value="Opening balance 0.00 Closing balance 100.00 Amount 87.50",
        ),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4 hybrid", filename="hybrid.pdf"),
            institution="DBS",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 1
    assert calls == [True, True, False]
    assert service._active_modality == "pdf_vision"


async def test_AC_extraction_pre_model_diagnostics_flushed_even_when_cancelled():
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
        patch.object(service, "_build_text_page_batches", return_value=[[{"type": "text", "text": "[Page 1]\n10.00"}]]),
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
    assert flushed[0]["modality"] == "pdf_text"
    assert flushed[0]["page_count"] == 1
    assert flushed[0]["batch_count"] == 1


async def test_AC_extraction_duplicate_currency_triggers_pass2_accounts_feedback():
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
        service._text_covers_all_pages = True
        return (pass1_dup if len(seen_feedback) == 1 else pass2_split), None

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=fake_with_meta),
        patch("src.extraction.extension.service.read_pdf_text_layer", return_value=None),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4", filename="carson.pdf"),
            institution="Carson Bank",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 2
    assert len(seen_feedback) == 2 and '"accounts"' in seen_feedback[1]


def test_AC_extraction_paged_merge_unnests_nested_accounts_across_batches():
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


async def test_AC_extraction_multi_batch_complete_digital_stops_after_pass1():
    """Multi-batch complete digital PDFs verified in text stop after Pass 1 (<150s budget)."""
    service = ExtractionService()
    tampered_payload = _bank("12.50")
    calls: list[bool] = []

    async def fake_with_meta(**kwargs):
        read_text = bool(kwargs.get("read_text_layer", True))
        calls.append(read_text)
        service._active_modality = "pdf_text" if read_text else "pdf_vision"
        service._active_page_count = 6
        service._active_batch_count = 2
        service._text_covers_all_pages = True
        service._active_pass_durations_ms.append(120)
        return dict(tampered_payload), None

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=fake_with_meta),
        patch(
            "src.extraction.extension.service.read_pdf_text_layer",
            return_value="Opening balance 0.00 Closing balance 100.00 Amount 87.50",
        ),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4 dummy", filename="tampered-2batch.pdf"),
            institution="DBS",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 1
    assert calls == [True]
    assert service._active_modality == "pdf_text"


async def test_AC_extraction_complete_digital_caps_at_two_passes_even_when_pass2_improves():
    """Single-batch complete digital PDFs cap at two passes even when Pass 2 reduces balance gap."""
    service = ExtractionService()
    calls: list[bool] = []

    async def fake_with_meta(**kwargs):
        read_text = bool(kwargs.get("read_text_layer", True))
        calls.append(read_text)
        service._active_modality = "pdf_text" if read_text else "pdf_vision"
        service._active_page_count = 6
        service._active_batch_count = 1
        service._text_covers_all_pages = True
        service._active_pass_durations_ms.append(100)
        gap = "20.00" if len(calls) == 1 else "12.50"
        return _bank(gap), None

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=fake_with_meta),
        patch(
            "src.extraction.extension.service.read_pdf_text_layer",
            return_value="Opening balance 0.00 Closing balance 100.00 Amount 80.00 Amount 87.50",
        ),
    ):
        slices, _ = await service.extract_document_slices(
            DocumentSource.resolve(path=None, content=b"%PDF-1.4 dummy", filename="improved-gap.pdf"),
            institution="DBS",
            user_id=__import__("uuid").uuid4(),
            file_type="pdf",
        )
    assert len(slices) == 1
    assert calls == [True, True]
    assert service._active_modality == "pdf_text"


async def test_AC_extraction_cancelled_error_preserves_partial_diagnostics():
    """Wall-clock CancelledError preserves partial modality, pass durations, and balance_gap."""
    import asyncio

    service = ExtractionService()
    service.api_key = "test-key"
    attempt_num = 0

    async def pass1_then_cancel(**kwargs):
        nonlocal attempt_num
        attempt_num += 1
        service._active_modality = "pdf_text"
        service._active_page_count = 6
        service._active_batch_count = 1
        if attempt_num == 1:
            service._text_covers_all_pages = False
            service._active_pass_durations_ms.append(42000)
            return _bank("12.50"), None
        raise asyncio.CancelledError

    with (
        patch.object(settings, "ai_extract_max_attempts", 3),
        patch.object(service, "_extract_financial_data_with_meta", side_effect=pass1_then_cancel),
        patch("src.extraction.extension.service.read_pdf_text_layer", return_value=None),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service.extract_document_slices(
                DocumentSource.resolve(path=None, content=b"%PDF-1.4", filename="slow.pdf"),
                institution="DBS",
                user_id=__import__("uuid").uuid4(),
                file_type="pdf",
            )
    assert service.last_run_diagnostics is not None
    assert service.last_run_diagnostics["modality"] == "pdf_text"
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
