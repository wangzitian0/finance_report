"""Multi-caliber closing/opening verification wiring tests (#3302)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import fitz
import pytest

from src.extraction import DocumentSource
from src.extraction.extension.service import ExtractionService
from src.observability import telemetry_metrics

pytestmark = pytest.mark.no_db

ROWS = [
    ("2026-05-02", "Salary Acme Pte Ltd", "3000.00", "IN"),
    ("2026-05-03", "Interest", "1.50", "IN"),
    ("2026-05-10", "Grocery Market", "85.40", "OUT"),
    ("2026-05-12", "Phone Plan", "23.60", "OUT"),
    ("2026-05-20", "Coffee House", "55.00", "OUT"),
]
COMPUTED_CLOSING = "4837.50"


def _header_payload(opening: str, closing: str) -> dict:
    return {
        "institution": "Stage One Routing Bank",
        "account_last4": "7702",
        "currency": "SGD",
        "period_start": "2026-05-01",
        "period_end": "2026-05-31",
        "opening_balance": opening,
        "closing_balance": closing,
    }


def _rows_payload(opening: str | None = "2000.00", closing: str | None = COMPUTED_CLOSING) -> dict:
    return {
        "institution": "Stage One Routing Bank",
        "account_last4": "7702",
        "currency": "SGD",
        "period_start": "2026-05-01",
        "period_end": "2026-05-31",
        "opening_balance": opening,
        "closing_balance": closing,
        "transactions": [
            {"date": d, "description": desc, "amount": amt, "direction": dir_} for d, desc, amt, dir_ in ROWS
        ],
    }


def _statement_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Stage One Routing Bank Statement")
    data = doc.tobytes()
    doc.close()
    return data


async def _parse_multicaliber(
    tmp_path,
    *,
    header: dict,
    rows: dict,
    targeted_rows: dict | None = None,
    file_type: str = "pdf",
    content: bytes | None = None,
):
    svc = ExtractionService()
    svc.api_key = "test-key"
    svc.multimodal_model = "test-vision-model"
    raw = content if content is not None else _statement_pdf()
    path = tmp_path / f"statement.{file_type}"
    path.write_bytes(raw)

    async def fake_model(*, messages, model, **kwargs):
        prompt_text = messages[0]["content"][0]["text"]
        if "HEADER & BALANCES CHECK ONLY" in prompt_text:
            return dict(header)
        if "TARGETED PAGE VERIFICATION" in prompt_text and targeted_rows is not None:
            return dict(targeted_rows)
        return dict(rows)

    with (
        patch.object(svc, "_extract_json_with_model", new=AsyncMock(side_effect=fake_model)),
        patch("src.extraction.extension.service.settings.ai_extract_max_attempts", 1),
    ):
        return await svc.parse_document(
            DocumentSource.resolve(path=path, content=raw),
            institution="Stage One Routing Bank",
            user_id=uuid4(),
            file_type=file_type,
        )


@pytest.mark.parametrize(
    ("header_closing", "review_expected"),
    [
        ("4837.55", True),
        (COMPUTED_CLOSING, False),
    ],
    ids=["caliber-mismatch-goes-review", "caliber-matched-keeps-high"],
)
async def test_AC_extraction_closing_balance_source_2_routing(tmp_path, header_closing, review_expected):
    res = await _parse_multicaliber(
        tmp_path,
        header=_header_payload("2000.00", header_closing),
        rows=_rows_payload(),
    )
    if review_expected:
        assert res.balance_validated is False
        assert res.confidence <= Decimal("0.80")
        assert len(res.transactions) == len(ROWS)
        assert res.review_reasons
    else:
        assert res.balance_validated is True
        assert res.confidence >= Decimal("0.85")
        assert res.review_reasons == ()


async def test_AC_extraction_3112_header_rows_discrepancy_emits_caliber_discrepancy_metric(tmp_path):
    with patch("src.extraction.extension.service.record_financial_invariant_violation") as record:
        res = await _parse_multicaliber(
            tmp_path,
            header=_header_payload("2000.00", "4999.00"),
            rows=_rows_payload(),
        )
    assert res.balance_validated is False
    assert res.confidence <= Decimal("0.80")
    assert len(res.transactions) == len(ROWS)
    recorded_kinds = [c.kwargs["kind"] for c in record.call_args_list]
    assert "caliber_discrepancy" in recorded_kinds
    assert "caliber_discrepancy" in telemetry_metrics.INVARIANT_VIOLATION_KINDS


async def test_AC_extraction_2918_image_upload_uses_multicaliber_verification(tmp_path):
    res = await _parse_multicaliber(
        tmp_path,
        header=_header_payload("2000.00", COMPUTED_CLOSING),
        rows=_rows_payload(opening=None, closing=None),
        file_type="png",
        content=b"\x89PNG\r\n\x1a\n",
    )
    assert res.balance_validated is True
    assert res.confidence >= Decimal("0.85")
    assert len(res.transactions) == len(ROWS)


async def test_AC_extraction_closing_balance_source_2_corrupt_pdf_fails_cleanly(tmp_path):
    svc = ExtractionService()
    svc.api_key = "test-key"
    svc.multimodal_model = "test-vision-model"
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"not a pdf")
    with pytest.raises(Exception, match="could not open PDF"):
        await svc.parse_document(
            DocumentSource.resolve(path=path, content=b"not a pdf"),
            institution="Stage One Routing Bank",
            user_id=uuid4(),
            file_type="pdf",
        )
