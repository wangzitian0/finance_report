"""Non-destructive draft hold tests: unreconciled statements stay PARSED/PENDING_REVIEW with draft rows (#3302)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import fitz
import pytest
from sqlalchemy import select

from src.extraction import BankStatementStatus, DocumentSource, Stage1Status
from src.extraction.base.validation import UNVERIFIED_SOURCE_SCORE_CAP
from src.extraction.extension.service import ExtractionService
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary


def _bank_payload(*, opening: str | None, closing: str | None, txns: list[dict]) -> dict:
    payload: dict = {
        "institution": "UOB",
        "account_last4": "6789",
        "currency": "SGD",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "transactions": txns,
    }
    if opening is not None:
        payload["opening_balance"] = opening
    if closing is not None:
        payload["closing_balance"] = closing
    return payload


async def _parse(tmp_path, payload: dict, *, collapse: int = 0, db=None, user_id=None):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "UOB Statement 2025-01")
    pdf = tmp_path / "stmt.pdf"
    pdf.write_bytes(doc.tobytes())
    doc.close()
    service = ExtractionService()
    with (
        patch.object(service, "extract_financial_data", new=AsyncMock(return_value=payload)),
        patch("src.extraction.extension.service.count_within_document_dedup_collapse", return_value=collapse),
    ):
        return await service.parse_document(
            DocumentSource.resolve(path=pdf, content=pdf.read_bytes()),
            institution="UOB",
            user_id=user_id or uuid4(),
            db=db,
        )


@pytest.mark.parametrize(
    ("payload", "collapse", "expected_valid", "expected_rows", "max_confidence"),
    [
        (
            _bank_payload(
                opening="1000.00",
                closing="9999.00",
                txns=[{"date": "2025-01-15", "description": "Salary", "amount": "100.00", "direction": "IN"}],
            ),
            0,
            False,
            1,
            Decimal("0.80"),
        ),
        (
            _bank_payload(
                opening="0.00",
                closing="110.00",
                txns=[
                    {"date": "2025-01-05", "description": "DEP A", "amount": "50.00", "direction": "IN"},
                    {"date": "2025-01-06", "description": "DEP B", "amount": "60.00", "direction": "IN"},
                ],
            ),
            1,
            False,
            2,
            Decimal("0.80"),
        ),
        (
            _bank_payload(
                opening="1000.00",
                closing=None,
                txns=[{"date": "2025-01-15", "description": "Salary", "amount": "100.00", "direction": "IN"}],
            ),
            0,
            None,
            1,
            Decimal("0.59"),
        ),
        (
            _bank_payload(
                opening="1000.00",
                closing="1100.00",
                txns=[{"date": "2025-01-15", "description": "Salary", "amount": "100.00", "direction": "IN"}],
            ),
            0,
            True,
            1,
            None,
        ),
    ],
    ids=["balance-mismatch-holds-rows", "dedup-collapse-holds-rows", "missing-closing", "balanced"],
)
async def test_AC20_9_non_destructive_hold_outcomes(
    tmp_path,
    payload: dict,
    collapse: int,
    expected_valid: bool | None,
    expected_rows: int,
    max_confidence: Decimal | None,
) -> None:
    result = await _parse(tmp_path, payload, collapse=collapse)
    assert result.balance_validated is expected_valid
    assert len(result.transactions) == expected_rows
    if expected_valid is not True:
        assert bool(result.review_reasons)
    if max_confidence is not None:
        assert result.confidence <= max_confidence


async def test_AC20_9_unreconciled_parse_persists_draft_rows_in_pending_review(tmp_path, db, test_user) -> None:
    result = await _parse(
        tmp_path,
        _bank_payload(
            opening="1000.00",
            closing="9999.00",
            txns=[{"date": "2025-01-15", "description": "Salary", "amount": "100.00", "direction": "IN"}],
        ),
        db=db,
        user_id=test_user.id,
    )
    await db.commit()
    persisted = (
        await db.execute(
            select(StatementSummary).where(
                StatementSummary.user_id == test_user.id,
                StatementSummary.file_hash == result.source_content_digest,
            )
        )
    ).scalar_one()
    persisted_txns = (
        (await db.execute(select(AtomicTransaction).where(AtomicTransaction.user_id == test_user.id))).scalars().all()
    )
    assert persisted.status == BankStatementStatus.PARSED
    assert persisted.stage1_status == Stage1Status.PENDING_REVIEW
    assert persisted.balance_validated is False
    assert (persisted.confidence_score or 0) <= UNVERIFIED_SOURCE_SCORE_CAP
    assert len(persisted_txns) == 1
    assert persisted_txns[0].description == "Salary"
    assert persisted_txns[0].amount == Decimal("100.00")
