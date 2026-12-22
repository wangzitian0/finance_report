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
