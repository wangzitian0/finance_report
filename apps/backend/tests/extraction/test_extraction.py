from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from reportlab.pdfgen import canvas

from src.extraction import DocumentSource
from src.extraction.base.validation import (
    _balance_progression_ratio,
    _currency_consistency_ratio,
    _safe_parse_decimal,
    compute_confidence_breakdown,
    evaluate_statement_balance,
)


def _eval(d: dict) -> dict:
    return evaluate_statement_balance(
        opening=_safe_parse_decimal(d.get("opening_balance")),
        closing=_safe_parse_decimal(d.get("closing_balance")),
        currency=d.get("currency"),
        currency_balances=d.get("balances"),
        transactions=d.get("transactions") or [],
    )


from src.extraction.extension.prompts.statement import get_parsing_prompt
from src.extraction.extension.service import ExtractionError, ExtractionService
from src.observability import detect_pii

FIXTURES = {
    "DBS": {
        "success": True,
        "institution": "DBS",
        "statement": {
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "opening_balance": "100.00",
            "closing_balance": "250.00",
            "currency": "SGD",
            "balance_validated": True,
            "confidence_score": 95,
        },
        "events": [
            {"date": "2025-01-05", "description": "Card payment", "amount": "50.00", "direction": "OUT"},
            {"date": "2025-01-10", "description": "Salary credit", "amount": "200.00", "direction": "IN"},
        ],
    },
    "MariBank": {
        "success": True,
        "institution": "MariBank",
        "statement": {
            "period_start": "2025-04-01",
            "period_end": "2025-04-30",
            "opening_balance": "0.00",
            "closing_balance": "18.00",
            "currency": "SGD",
            "balance_validated": True,
        },
        "events": [
            {"date": "2025-04-03", "description": "Card payment", "amount": "12.00", "direction": "OUT"},
            {"date": "2025-04-15", "description": "Transfer in", "amount": "30.00", "direction": "IN"},
        ],
    },
    "GXS": {
        "success": True,
        "institution": "GXS",
        "statement": {
            "period_start": "2025-06-01",
            "period_end": "2025-06-30",
            "opening_balance": "0.00",
            "closing_balance": "0.25",
            "currency": "SGD",
            "balance_validated": True,
        },
        "events": [
            {"date": f"2025-06-{day:02d}", "description": "Interest", "amount": "0.01", "direction": "IN"}
            for day in range(1, 26)
        ],
    },
}


def _extracted(txns: list[dict], *, institution: str = "DBS", currency: str | None = None, **extra) -> dict:
    base = {
        "institution": institution,
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "0.00",
        "closing_balance": "100.00",
        "transactions": txns,
    }
    if currency is not None:
        base["currency"] = currency
    return {**base, **extra}


@pytest.mark.parametrize(
    ("opening", "closing", "txns", "valid", "diff", "note_sub"),
    [
        (
            "1000.00",
            "1100.00",
            [{"amount": "200.00", "direction": "IN"}, {"amount": "100.00", "direction": "OUT"}],
            True,
            "0.00",
            None,
        ),
        ("1000.00", "2000.00", [{"amount": "100.00", "direction": "IN"}], False, None, "mismatch"),
        ("1000.00", "1100.001", [{"amount": "100.00", "direction": "IN"}], True, None, None),
        ("1000.00", "1100.01", [{"amount": "100.00", "direction": "IN"}], False, None, "mismatch"),
    ],
)
def test_balance_validation(opening, closing, txns, valid, diff, note_sub):
    result = _eval({"opening_balance": opening, "closing_balance": closing, "transactions": txns})
    assert (
        result["balance_valid"] is valid
        and (diff is None or result["difference"] == diff)
        and (note_sub is None or note_sub in result["notes"].lower())
    )


@pytest.mark.parametrize(
    ("extracted", "validation", "low", "high"),
    [
        (
            _extracted(
                [{"date": "2025-01-15", "amount": "100.00", "direction": "IN"}],
                opening_balance="1000.00",
                closing_balance="1100.00",
            ),
            {"balance_valid": True, "difference": "0.00"},
            85,
            100,
        ),
        (
            _extracted(
                [{"date": "2025-01-15", "amount": "100.00", "direction": "IN"}],
                opening_balance="1000.00",
                closing_balance="1105.00",
            ),
            {"balance_valid": False, "difference": "5.00"},
            60,
            84,
        ),
        (
            {
                "institution": "DBS",
                "period_start": "invalid-date",
                "period_end": "2025-01-31",
                "opening_balance": "0",
                "closing_balance": "0",
                "transactions": [],
            },
            {"balance_valid": False, "difference": "100.00"},
            0,
            59,
        ),
        (
            {
                "institution": "DBS",
                "period_start": "2025-01-01",
                "period_end": "2025-01-31",
                "opening_balance": "0",
                "closing_balance": "0",
            },
            {"balance_valid": True, "difference": "0.00"},
            0,
            100,
        ),
    ],
)
def test_confidence_bands(extracted, validation, low, high):
    assert low <= compute_confidence_breakdown(extracted, validation).score <= high


@pytest.mark.parametrize("name", list(FIXTURES))
def test_fixture_structure_and_invariants(name):
    fx = FIXTURES[name]
    assert (
        fx["success"] is True
        and fx["institution"] == name
        and fx["events"]
        and all(len(e["date"]) == 10 and e["date"][4] == "-" for e in fx["events"])
    )
    dbs = FIXTURES["DBS"]
    net = sum(Decimal(e["amount"]) if e["direction"] == "IN" else -Decimal(e["amount"]) for e in dbs["events"])
    assert abs(
        Decimal(dbs["statement"]["closing_balance"]) - (Decimal(dbs["statement"]["opening_balance"]) + net)
    ) < Decimal("1.00")
    assert (
        all(detect_pii(e["description"]) == [] for e in FIXTURES["MariBank"]["events"])
        and sum(1 for e in FIXTURES["GXS"]["events"] if "Interest" in e["description"]) > 20
    )


@pytest.mark.parametrize(
    ("institution", "required_groups"),
    [
        (
            None,
            [
                ["financial statement parser"],
                ["JSON"],
                ["transactions"],
                ["MULTI-SECTION"],
                ["EVERY section"],
                ["ONLY when the document explicitly prints it; otherwise null"],
                ["NEVER derive, compute, or adjust a balance"],
                ["the column that holds the amount decides the direction"],
                ["NEVER compute it"],
                ["NEVER invent, fabricate"],
                ["NEVER cross-summed"],
                ["EXACTLY ONCE"],
                ["do NOT double-count"],
            ],
        ),
        ("DBS", [["DBS"], ["Singapore", "GIRO", "PayNow"]]),
        ("CMB", [["CMB", "招商"], ["Chinese", "中文"]]),
        ("UnknownBank", [["financial statement parser"]]),
        ("Futu", [["Futu", "富途"]]),
        ("GXS", [["GXS"]]),
        ("MariBank", [["MariBank"], ["Buy - Mari Invest"], ["Sell - Mari Invest"]]),
    ],
)
def test_get_parsing_prompt(institution, required_groups):
    prompt = get_parsing_prompt() if institution is None else get_parsing_prompt(institution)
    assert all(
        any((s in prompt.lower() if s == "financial statement parser" else s in prompt) for s in alts)
        for alts in required_groups
    )


@pytest.mark.parametrize(
    ("file_type", "mime", "data", "expected_type"),
    [
        ("pdf", "application/pdf", "https://s3.example.test/bucket/statement.pdf?signature=secret", "image_url"),
        ("pdf", "application/pdf", "data:application/pdf;base64,JVBERi0xLjQ=", "file"),
        ("png", "image/png", "data:image/png;base64,iVBORw0KGgo=", "image_url"),
        ("jpg", "image/jpeg", "data:image/jpeg;base64,/9j/4AAQSkZJRg==", "image_url"),
        ("jpeg", "image/jpeg", "https://example.com/statement.jpeg", "image_url"),
    ],
)
def test_media_payload_types(file_type, mime, data, expected_type):
    payload = ExtractionService()._build_media_payload(file_type, mime, data)
    assert payload["type"] == expected_type and (
        payload["file"] == {"filename": "statement.pdf", "file_data": data}
        if expected_type == "file"
        else payload["image_url"]["url"] == data
    )


async def test_pdf_render_institution_detection_and_service_helpers():
    service = ExtractionService()
    buf = BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 720, "DBS statement fixture")
    pdf.save()
    batches = service._render_pdf_pages_as_image_payload_batches(buf.getvalue())
    assert len(batches) == len(batches[0]) == 1 and batches[0][0]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )

    with pytest.raises(ExtractionError, match="No valid file content or accessible URL"):
        service._build_ai_file_input(
            file_content=None,
            file_url="http://10.0.0.5/statements/file.pdf?token=secret",
            file_type="pdf",
            mime_type="application/pdf",
            prefer_url=True,
        )
    with pytest.raises(ExtractionError, match="Institution is required for CSV"):
        await service.parse_document(
            DocumentSource.resolve(path=Path("test.csv"), content=b"date,amount\n2025-01-01,100"),
            institution=None,
            user_id=uuid4(),
            file_type="csv",
            account_id=None,
        )
    with pytest.raises(Exception) as exc_info:
        await service.parse_document(
            DocumentSource.resolve(path=Path("test.pdf"), content=b"fake pdf content"),
            institution=None,
            user_id=uuid4(),
            file_type="pdf",
            account_id=None,
        )
    assert "Institution is required" not in str(exc_info.value)
    with pytest.raises(ExtractionError, match="File content is required"):
        await service.parse_document(
            DocumentSource(path=Path("test.pdf"), content=None, url=None, content_hash="0" * 64, filename="test.pdf"),
            institution="DBS",
            user_id=uuid4(),
            file_type="pdf",
            account_id=None,
        )

    d = service._safe_date("2025-01-01")
    assert (
        (d.year, d.month, d.day),
        service._safe_decimal("100.50", required=False),
        service._safe_decimal(None, required=False),
    ) == ((2025, 1, 1), Decimal("100.50"), None)
    for fn, arg, match in [
        (service._safe_date, "invalid-date", "Invalid date format"),
        (service._safe_date, None, "Date is required"),
        (lambda v: service._safe_decimal(v, required=False), "abc", "Invalid decimal value"),
        (lambda v: service._safe_decimal(v, required=True), None, "Decimal value is required"),
    ]:
        with pytest.raises(ValueError, match=match):
            fn(arg)


@pytest.mark.parametrize(
    ("txns", "expected"),
    [
        (
            [
                {"balance_after": "1000.00", "amount": "100.00", "direction": "IN"},
                {"balance_after": "1100.00", "amount": "100.00", "direction": "IN"},
                {"balance_after": "1050.00", "amount": "50.00", "direction": "OUT"},
            ],
            Decimal("1"),
        ),
        (
            [
                {"balance_after": "1000.00", "amount": "100.00", "direction": "IN"},
                {"balance_after": "5000.00", "amount": "100.00", "direction": "IN"},
            ],
            Decimal("0"),
        ),
        ([{"balance_after": "1000.00", "amount": "100.00", "direction": "IN"}], Decimal("0")),
        ([{"amount": "100.00", "direction": "IN"}, {"amount": "200.00", "direction": "OUT"}], Decimal("0")),
        ([], Decimal("0")),
        (
            [
                {"balance_after": "1000.00", "amount": "100.00", "direction": "IN"},
                {"balance_after": "1100.00", "amount": "100.00", "direction": "IN"},
                {"balance_after": "9999.00", "amount": "50.00", "direction": "OUT"},
            ],
            Decimal("0.5"),
        ),
    ],
)
def test_progression(txns, expected):
    assert _balance_progression_ratio(txns) == expected


@pytest.mark.parametrize(
    ("txns", "header", "expected"),
    [
        ([{"currency": "SGD"}, {"currency": "SGD"}, {"currency": "SGD"}], "SGD", Decimal("1")),
        ([{"currency": "USD"}, {"currency": "EUR"}], "SGD", Decimal("0")),
        ([{"currency": "SGD"}, {"currency": "SGD"}, {"currency": "USD"}], None, Decimal("2") / Decimal("3")),
        ([{"amount": "100"}, {"amount": "200"}], "SGD", Decimal("0")),
        ([], "SGD", Decimal("0")),
        ([{"currency": "SGD"}, {"currency": "USD"}, {"currency": "SGD"}, {"currency": "SGD"}], "SGD", Decimal("0.75")),
        ([{"currency": "SGD"}, {"amount": "100"}, {"amount": "200"}], "SGD", Decimal("1") / Decimal("3")),
    ],
)
def test_consistency(txns, header, expected):
    assert _currency_consistency_ratio(txns, header) == expected


@pytest.mark.parametrize(
    ("txns", "opening", "closing", "currency", "expected_min"),
    [
        (
            [
                {
                    "date": "2025-01-01",
                    "description": "A",
                    "amount": "100.00",
                    "direction": "IN",
                    "currency": "SGD",
                    "balance_after": "1000.00",
                },
                {
                    "date": "2025-01-02",
                    "description": "B",
                    "amount": "50.00",
                    "direction": "IN",
                    "currency": "SGD",
                    "balance_after": "1050.00",
                },
            ],
            "900.00",
            "1050.00",
            "SGD",
            90,
        ),
        (
            [{"date": "2025-01-01", "description": "A", "amount": "100.00", "direction": "IN"}],
            "0.00",
            "100.00",
            None,
            85,
        ),
    ],
)
def test_v2_scoring(txns, opening, closing, currency, expected_min):
    score = compute_confidence_breakdown(
        _extracted(txns, opening_balance=opening, closing_balance=closing, currency=currency),
        {"balance_valid": True, "difference": "0.00"},
    ).score
    if expected_min == 85:
        assert score == 85
    else:
        assert score >= expected_min


def test_brokerage_and_effective_count_penalty():
    bal = {"balance_valid": True, "difference": "0.00"}
    one_broker = _extracted(
        [{"date": "2025-06-15", "description": "Aggregate", "amount": "100.00", "direction": "IN", "currency": "HKD"}],
        institution="Futu",
        currency="HKD",
        period_start="2025-06-01",
        period_end="2025-06-30",
    )
    two_broker = _extracted(
        [
            {"date": "2025-06-10", "description": "Buy", "amount": "40.00", "direction": "OUT", "currency": "HKD"},
            {"date": "2025-06-20", "description": "Sell", "amount": "140.00", "direction": "IN", "currency": "HKD"},
        ],
        institution="Futu",
        currency="HKD",
        period_start="2025-06-01",
        period_end="2025-06-30",
    )
    unpenalized, penalized = (
        compute_confidence_breakdown(one_broker, bal, is_brokerage=False).score,
        compute_confidence_breakdown(one_broker, bal, is_brokerage=True).score,
    )
    not_capped, capped = (
        compute_confidence_breakdown(two_broker, bal, is_brokerage=True).score,
        compute_confidence_breakdown(two_broker, bal, is_brokerage=True, effective_txn_count=1).score,
    )
    assert (
        penalized <= 60 < unpenalized
        and compute_confidence_breakdown(one_broker, bal).score == unpenalized
        and capped <= 60 < not_capped
    )
    assert (
        compute_confidence_breakdown(
            _extracted([{"date": "2025-01-01", "description": "A", "amount": "100.00", "direction": "IN"}]),
            bal,
            is_brokerage=False,
        ).score
        == 85
    )


def test_independent_channels_combine_as_one_minus_product_of_errors():
    txns = [
        {"date": "2025-01-01", "description": "A", "amount": "100.00", "direction": "IN", "currency": "SGD"},
        {"date": "2025-01-02", "description": "B", "amount": "50.00", "direction": "OUT", "currency": "SGD"},
    ]
    extracted = {
        "institution": "DBS",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "900.00",
        "closing_balance": "950.00",
        "currency": "SGD",
        "transactions": txns,
    }
    verified = compute_confidence_breakdown(
        extracted,
        {"balance_valid": True, "balance_proof_available": True, "difference": "0.00"},
        source_verified=True,
        split_meta_agreed=True,
    )
    unverified_single = compute_confidence_breakdown(
        extracted,
        {"balance_valid": True, "balance_proof_available": True, "difference": "0.00"},
        source_verified=False,
        split_meta_agreed=False,
    )
    missing_printed = compute_confidence_breakdown(
        {**extracted, "opening_balance": None},
        {"balance_valid": False, "balance_proof_available": False, "difference": "0.00"},
        source_verified=False,
    )
    assert verified.score >= 95
    assert verified.combined_probability > unverified_single.combined_probability
    assert unverified_single.score < 85
    assert missing_printed.score <= 59


async def test_parse_document_activates_split_single_batch_on_vision_images():
    from unittest.mock import AsyncMock, patch

    service = ExtractionService()
    service.api_key = "test-key"
    service.multimodal_model = "test-vision-model"
    calls: list[str] = []

    async def fake_model(*, messages, model, **kwargs):
        prompt_text = messages[0]["content"][0]["text"]
        calls.append(prompt_text)
        if "HEADER & BALANCES CHECK ONLY" in prompt_text:
            return {
                "institution": "DBS",
                "currency": "SGD",
                "period_start": "2025-01-01",
                "period_end": "2025-01-31",
                "opening_balance": "100.00",
                "closing_balance": "110.00",
            }
        return {
            "opening_balance": "100.00",
            "closing_balance": "110.00",
            "transactions": [{"date": "2025-01-05", "description": "Deposit", "amount": "10.00", "direction": "IN"}],
        }

    service._extract_json_with_model = AsyncMock(side_effect=fake_model)
    with patch.object(
        service,
        "_build_vision_media_payload_batches",
        return_value=[[{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]],
    ):
        result = await service.parse_document(
            DocumentSource.resolve(path=Path("scan.png"), content=b"png-bytes", filename="scan.png"),
            institution="DBS",
            user_id=uuid4(),
            file_type="png",
        )
    assert len(calls) == 2
    # Both independent calibers run concurrently even for single-image receipts and agree.
    assert sum("HEADER & BALANCES CHECK ONLY" in prompt for prompt in calls) == 1
    assert result.requires_review is False
    assert result.balance_validated is True
    assert result.confidence >= Decimal("0.85")


@pytest.mark.no_db
async def test_brokerage_position_snapshot_without_institution_persists_as_parsed():
    """#3167: brokerage/POSITION_SNAPSHOT without an institution stays PARSED with missing fact, not ExtractionError."""
    from unittest.mock import AsyncMock

    from src.extraction import StatementEvidenceType

    service = ExtractionService()
    payload = {
        "institution": None,
        "currency": "USD",
        "period_start": "2026-06-30",
        "period_end": "2026-06-30",
        "positions": [
            {
                "symbol": "AAPL",
                "quantity": "10",
                "market_value": "2000.00",
                "currency": "USD",
                "snapshot_date": "2026-06-30",
            }
        ],
        "transactions": [],
    }
    service.extract_financial_data = AsyncMock(return_value=payload)
    result = await service.parse_document(
        DocumentSource.resolve(path=Path("brokerage_holdings.pdf"), content=b"%PDF-1.4 dummy", filename="holdings.pdf"),
        institution=None,
        user_id=uuid4(),
        file_type="pdf",
    )
    assert result.evidence_type is StatementEvidenceType.POSITION_SNAPSHOT
    assert result.institution is None
    assert "institution" in result.missing_required_facts
    assert any("institution" in reason.lower() for reason in result.review_reasons)


async def test_validate_balance_chain_refuses_missing_opening_balance(db, test_user):
    """#3112: missing opening_balance must not silently substitute Decimal('0') and pass validation."""
    from datetime import date

    from src.extraction.base.source_vocabulary import BankStatementStatus, TransactionDirection
    from src.extraction.extension.statement_validation import (
        BalanceChainValidationError,
        _raise_if_balance_chain_invalid,
        validate_balance_chain,
    )
    from src.extraction.orm.layer2 import AtomicTransaction
    from src.extraction.orm.statement_summary import StatementSummary

    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=f"missing_open_{uuid4().hex[:8]}",
        institution="DBS",
        currency="SGD",
        opening_balance=None,
        closing_balance=Decimal("100.00"),
        status=BankStatementStatus.PARSED,
    )
    db.add(stmt)
    await db.flush()
    txn = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2025, 1, 15),
        description="Salary",
        amount=Decimal("100.00"),
        direction=TransactionDirection.IN,
        currency="SGD",
        dedup_hash=f"missing_open_txn_{uuid4().hex[:8]}",
        source_documents=[],
    )
    validation = await validate_balance_chain(
        db, stmt.id, statement=stmt, transactions=[txn], include_previous_statement=False
    )
    assert (
        validation["opening_balance"],
        validation["opening_known"],
        validation["opening_match"],
        validation["closing_match"],
        validation["balance_valid"],
    ) == (None, False, False, False, False)
    with pytest.raises(BalanceChainValidationError, match="Opening balance is required"):
        _raise_if_balance_chain_invalid(validation)


@pytest.mark.no_db
def test_reading_findings_guides_missing_institution_check():
    """#3167: pass-2 findings guide checking headers, footers, disclaimers, URLs, and logos when institution is missing."""
    from src.extraction.base.findings import FindingCode, reading_findings

    findings = reading_findings(
        {
            "institution": None,
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "currency": "USD",
        },
        institution_given=False,
    )
    missing = [f for f in findings if f.code is FindingCode.MISSING_FACT]
    assert len(missing) == 1
    assert "institution" in missing[0].feedback
    assert "page headers, footers, legal disclaimers, URLs, and logo text" in missing[0].feedback


@pytest.mark.no_db
def test_reading_findings_flags_out_of_period_transaction_dates():
    """Out-of-period transaction dates trigger ROW_INVALID feedback while a 7-day pre-period window is allowed."""
    from src.extraction.base.findings import FindingCode, reading_findings

    findings = reading_findings(
        {
            "institution": "DBS",
            "currency": "SGD",
            "period_start": "2025-03-01",
            "period_end": "2025-03-31",
            "opening_balance": "1000.00",
            "closing_balance": "1200.00",
            "transactions": [
                {"date": "2025-02-26", "amount": "100.00", "direction": "IN"},
                {"date": "2025-03-15", "amount": "100.00", "direction": "IN"},
                {"date": "2025-05-03", "amount": "50.00", "direction": "OUT"},
                {"date": "2025-02-01", "amount": "50.00", "direction": "IN"},
            ],
        },
        institution_given=True,
    )
    row_invalid = [f for f in findings if f.code is FindingCode.ROW_INVALID]
    assert len(row_invalid) == 1
    assert row_invalid[0].rows == (3, 4)
    assert "2025-03-01 to 2025-03-31" in row_invalid[0].feedback


@pytest.mark.no_db
def test_analyze_statement_balance_payload_inverts_credit_card_with_in_purchases():
    """Credit-card positive balance-owed payloads with IN purchases flip balances and row directions."""
    from src.extraction.base.validation import analyze_statement_balance_payload

    payload = {
        "institution": "Liberty National Bank",
        "currency": "USD",
        "opening_balance": "1847.32",
        "closing_balance": "9532.91",
        "transactions": [
            {
                "date": "2025-10-02",
                "description": "Purchases",
                "amount": "7699.43",
                "direction": "IN",
                "balance_after": "9546.75",
            },
            {
                "date": "2025-10-05",
                "description": "Payment, Credits",
                "amount": "13.84",
                "direction": "OUT",
                "balance_after": "9532.91",
            },
        ],
    }

    unchanged = analyze_statement_balance_payload(
        {**payload, "transactions": [dict(t) for t in payload["transactions"]]}, is_credit_card=False
    )
    assert unchanged.printed_opening_balance == Decimal("1847.32")
    assert unchanged.printed_closing_balance == Decimal("9532.91")
    assert [t["direction"] for t in unchanged.payload["transactions"]] == ["IN", "OUT"]

    flipped = analyze_statement_balance_payload(
        {**payload, "transactions": [dict(t) for t in payload["transactions"]]}, is_credit_card=True
    )
    assert flipped.printed_opening_balance == Decimal("-1847.32")
    assert flipped.printed_closing_balance == Decimal("-9532.91")
    assert [t["direction"] for t in flipped.payload["transactions"]] == ["OUT", "IN"]
    assert [t["balance_after"] for t in flipped.payload["transactions"]] == ["-9546.75", "-9532.91"]


@pytest.mark.no_db
def test_looks_like_credit_card_pdf_detects_billing_markers_without_bank_false_positives():
    """Page-1 billing markers identify card statements while bank repayment lines stay unaffected."""

    def _pdf_with_text(lines: list[str]) -> bytes:
        buf = BytesIO()
        c = canvas.Canvas(buf)
        y = 750
        for line in lines:
            c.drawString(72, y, line)
            y -= 20
        c.showPage()
        c.save()
        return buf.getvalue()

    card_pdf = _pdf_with_text(["Liberty National Bank", "New Balance 9,532.91", "Minimum Payment Due 95.33"])
    bank_pdf = _pdf_with_text(["DBS Savings Account", "05 Mar 2025 Credit Card Repayment 500.00"])

    assert (
        ExtractionService._looks_like_credit_card_pdf(
            card_pdf, filename="bsb_002_liberty_national.pdf", institution="Liberty National Bank"
        )
        is True
    )
    assert (
        ExtractionService._looks_like_credit_card_pdf(bank_pdf, filename="dbs_statement.pdf", institution="DBS Bank")
        is False
    )
