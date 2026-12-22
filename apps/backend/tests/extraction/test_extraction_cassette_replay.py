from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from infra2_sdk.llm import DecodingSpec
from sqlalchemy import select

from src.config import settings
from src.extraction import BankStatementStatus, DocumentSource
from src.extraction.base.validation import _safe_parse_decimal, evaluate_statement_balance
from src.extraction.extension.service import ExtractionError, ExtractionService
from src.extraction.orm.layer2 import AtomicTransaction
from src.llm.extension.agent import CallSite, complete_text
from tests.statement_ingestion import parse_and_load_statement_projection

_VISION_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "vision"


# Recordings (#3153): `LLM_API_KEY=<key> pytest --record-mode=rewrite tests/extraction/test_extraction_cassette_replay.py`.
#
# A recording answers only the request body that it was recorded for, so a change of a statement prompt fails the
# replay until it is recorded again (#3149). The two failure-path tests run one pass: the loop of passes and its
# feedback have tests of their own, and a later pass reads page images, whose bytes depend on the renderer.


@pytest.mark.no_db
@pytest.mark.vcr
async def test_extraction_of_a_text_pdf_through_the_service_via_replay(vcr_llm) -> None:
    """The production request of the extraction service for a text PDF, answered by the recorded reply."""
    service = ExtractionService()
    res = await service.extract_financial_data(
        file_content=(_VISION_DIR / "simple_statement.pdf").read_bytes(),
        institution="ACME",
        file_type="pdf",
        filename="simple_statement.pdf",
    )
    bal = evaluate_statement_balance(
        opening=_safe_parse_decimal(res.get("opening_balance")),
        closing=_safe_parse_decimal(res.get("closing_balance")),
        currency=res.get("currency"),
        currency_balances=None,
        transactions=res["transactions"],
    )
    assert len(res["transactions"]) == 3 and bal["balance_valid"] is True


@pytest.mark.vcr
async def test_llm_14_2_3_replay_failure_paths(db, test_user, monkeypatch: pytest.MonkeyPatch, vcr_llm) -> None:
    monkeypatch.setattr(settings, "ai_extract_max_attempts", 1)
    service = ExtractionService()
    no_dates_pdf = _VISION_DIR / "unhappy_no_dates_at_all.pdf"
    with pytest.raises(ExtractionError, match="Transaction missing required fields: date or amount"):
        await service.parse_document(
            DocumentSource.resolve(path=no_dates_pdf, content=no_dates_pdf.read_bytes()),
            institution="ACME",
            user_id=uuid4(),
            file_type="pdf",
        )

    unrec_pdf = _VISION_DIR / "unhappy_balance_unreconciled.pdf"
    result, summary, _ = await parse_and_load_statement_projection(
        service,
        db=db,
        source=DocumentSource.resolve(path=unrec_pdf, content=unrec_pdf.read_bytes()),
        institution="ACME",
        user_id=test_user.id,
        file_type="pdf",
    )
    persisted = (
        (await db.execute(select(AtomicTransaction).where(AtomicTransaction.user_id == test_user.id))).scalars().all()
    )
    assert (summary.status, result.balance_validated) == (BankStatementStatus.PARSED, False)
    assert len(persisted) > 0
