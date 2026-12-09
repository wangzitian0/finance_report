"""Balance equation validation and running-balance direction repair tests (#2987, #3328)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import fitz
from tests._support.log_capture import capture_structured_logs

from src.extraction import BankStatementStatus, DocumentSource, Stage1Status
from src.extraction.extension.service import ExtractionService
from src.extraction.extension.statement_posting import try_auto_approve_high_confidence_statement
from src.extraction.orm.statement_summary import StatementSummary
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account
from tests.statement_ingestion import posting_dependencies

ROWS = [
    ("2026-05-02", "Salary Acme Pte Ltd", "3000.00", "IN", "5000.00"),
    ("2026-05-03", "Interest", "1.50", "IN", "5001.50"),
    ("2026-05-10", "Grocery Market", "85.40", "OUT", "4916.10"),
    ("2026-05-12", "Phone Plan", "23.60", "OUT", "4892.50"),
    ("2026-05-20", "Coffee House", "55.00", "OUT", "4837.50"),
]


def _payload(**row_changes: dict) -> dict:
    rows = [
        {"date": d, "description": desc, "amount": amt, "direction": dir_, "balance_after": bal}
        for d, desc, amt, dir_, bal in ROWS
    ]
    for index, change in row_changes.items():
        rows[int(index.removeprefix("row"))].update(change)
    return {
        "institution": "Row Check Bank",
        "account_last4": "7702",
        "currency": "SGD",
        "period_start": "2026-05-01",
        "period_end": "2026-05-31",
        "opening_balance": "2000.00",
        "closing_balance": "4837.50",
        "transactions": rows,
    }


def _statement_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Row Check Bank 2026-05")
    data = doc.tobytes()
    doc.close()
    return data


async def _parse(tmp_path, payload: dict):
    svc = ExtractionService()
    content = _statement_pdf()
    path = tmp_path / "statement.pdf"
    path.write_bytes(content)
    with patch.object(svc, "extract_financial_data", new=AsyncMock(return_value=payload)):
        return await svc.parse_document(
            DocumentSource.resolve(path=path, content=content),
            institution="Row Check Bank",
            user_id=uuid4(),
            file_type="pdf",
        )


async def test_extraction_2987_4_balanced_extraction_passes_and_misread_amount_holds_drafts(tmp_path):
    clean = await _parse(tmp_path, _payload())
    assert clean.review_reasons == () and clean.confidence >= Decimal("0.85")

    flagged = await _parse(tmp_path, _payload(row3={"amount": "28.60"}))
    assert len(flagged.transactions) == 5
    assert flagged.balance_validated is False
    assert flagged.confidence < Decimal("0.85")
    assert any("balance mismatch" in reason.lower() for reason in flagged.review_reasons)


async def test_extraction_2987_6_a_direction_that_the_balance_contradicts_is_repaired_and_logged(tmp_path):
    """The row takes the direction of the balance step, and one log line counts the conflict."""
    with capture_structured_logs() as clean_logs:
        clean = await _parse(tmp_path, _payload())
    assert [e for e in clean_logs if e["event"] == "statement.extraction.directions_repaired"] == []

    with capture_structured_logs() as logs:
        repaired = await _parse(tmp_path, _payload(row2={"direction": "IN"}))
    assert [str(t.direction).rsplit(".", 1)[-1].upper() for t in repaired.transactions] == [
        str(t.direction).rsplit(".", 1)[-1].upper() for t in clean.transactions
    ]
    assert str(repaired.transactions[2].direction).rsplit(".", 1)[-1].upper() == "OUT"
    entries = [e for e in logs if e["event"] == "statement.extraction.directions_repaired"]
    assert entries == [
        {
            "event": "statement.extraction.directions_repaired",
            "log_level": "warning",
            "row_count": 5,
            "repaired_count": 1,
        }
    ]


async def test_auto_approve_balance_mismatch_clears_balance_validated_flag(db, test_user):
    custody_account = await create_statement_account(db, test_user.id, "DBS Validation Test Account")
    statement = build_statement(test_user.id, "hash_balance_mismatch_clears_flag", 90)
    (
        statement.status,
        statement.balance_validated,
        statement.account_id,
        statement.opening_balance,
        statement.closing_balance,
        statement.currency,
    ) = (BankStatementStatus.APPROVED, True, custody_account.id, Decimal("2000.00"), Decimal("4837.55"), "SGD")
    db.add(statement)
    await db.flush()
    await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 10),
        description="Payment received",
        amount=Decimal("2837.50"),
        direction="IN",
    )
    await db.commit()
    created = await try_auto_approve_high_confidence_statement(
        db, statement.id, test_user.id, dependencies=posting_dependencies()
    )
    refreshed = await db.get(StatementSummary, statement.id)
    assert refreshed is not None and (
        created,
        refreshed.status,
        refreshed.stage1_status,
        refreshed.balance_validated,
        refreshed.validation_error,
    ) == (
        0,
        BankStatementStatus.PARSED,
        Stage1Status.PENDING_REVIEW,
        False,
        "Balance mismatch: delta=0.05 exceeds tolerance 0.001",
    )
