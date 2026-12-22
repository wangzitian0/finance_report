from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.database import create_session_maker_from_db
from src.extraction import (
    BankStatementStatus,
    DocumentSource,
    DocumentType,
    ExtractionMethod,
    ParseJob,
    Stage1Status,
    StatementEvidenceType,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.base.result import (
    ExtractedTransactionFact,
    SourceProvenance,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.extension import statement_parsing
from src.extraction.extension.brokerage_positions import looks_like_brokerage_payload, parse_brokerage_positions
from src.extraction.extension.brokerage_statement_payload import (
    _enrich_brokerage_payload_from_statement,
    brokerage_payload_from_extraction_result,
)
from src.extraction.extension.prompts.statement import get_parsing_prompt
from src.extraction.extension.result_contract import build_statement_extraction_result
from src.extraction.extension.service import ExtractionError, ExtractionService
from src.extraction.extension.statement_parsing import _count_brokerage_positions, route_brokerage_for_review_if_present
from src.extraction.orm.layer2 import AtomicPosition, AtomicTransaction, TransactionDirection
from src.extraction.orm.statement_summary import StatementSummary
from src.portfolio.orm.portfolio import ManagedPosition
from tests.factories import StatementSummaryFactory
from tests.statement_ingestion import execute_statement_ingestion as parse_statement_background, run_for


def test_looks_like_brokerage_payload_detection_enrichment_and_prompt():
    assert (
        not looks_like_brokerage_payload({"positions": []}, filename="unknown.pdf")
        and looks_like_brokerage_payload(
            {"statement": {"holdings": []}}, filename="statement.pdf", institution="Interactive Brokers"
        )
        and not looks_like_brokerage_payload(
            {"institution": "DBS", "transactions": []}, filename="dbs-statement.pdf", institution="DBS"
        )
    )
    assert (
        _count_brokerage_positions({"positions": [{}, {}]}),
        _count_brokerage_positions({"statement": {"holdings": [{}]}}),
        _count_brokerage_positions({"statement": {"positions": [{}, {}, {}]}}),
        _count_brokerage_positions({}),
        _count_brokerage_positions({"statement": {"holdings": "unstructured"}}),
    ) == (2, 1, 3, None, None)
    assert (
        parse_brokerage_positions(
            {
                "institution": "Moomoo",
                "transactions": [{"raw_text": "Subscription X FULLERTON SGD CASH FUND SGD 2026/05/18 X . . ."}],
            },
            filename="moomoo-statement.pdf",
        )
        == []
    )

    res = StatementExtractionResult.create(
        producer_version="extractor@brokerage-test",
        source_content_digest="c" * 64,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        statement_currency="SGD",
        institution="Moomoo",
        account_last4="1582",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        balances=(),
        transactions=(
            ExtractedTransactionFact(
                fact_id="moomoo-txn-1",
                transaction_date=date(2026, 5, 18),
                description="Fullerton SGD Money Market Fund",
                amount=Decimal("1250.50"),
                direction="IN",
                currency="SGD",
                balance_after=None,
                confidence=Decimal("0.95"),
            ),
        ),
        positions=(),
        confidence=Decimal("0.95"),
        balance_validated=None,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.GOLDEN_FIXTURE,
            provider="fixture-provider",
            model="fixture-model-v1",
        ),
    )
    payload = brokerage_payload_from_extraction_result(res)
    snaps = parse_brokerage_positions(payload, filename="moomoo-2605.pdf")
    assert payload is not None and (
        payload["positions"],
        payload["statement"]["currency"],
        len(payload["transactions"]),
        payload["transactions"] == payload["events"],
        len(snaps),
        snaps[0].asset_identifier,
        snaps[0].market_value,
    ) == ([], "SGD", 1, True, 1, "Fullerton SGD Money Market Fund", Decimal("1250.50"))

    stmt = StatementSummaryFactory.build(
        institution="Moomoo",
        currency="SGD",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        status=BankStatementStatus.PARSED,
    )
    txn = AtomicTransaction(
        user_id=stmt.user_id,
        txn_date=date(2026, 5, 18),
        description="Fullerton SGD Money Market Fund",
        amount=Decimal("1250.50"),
        direction=TransactionDirection.IN,
        currency="SGD",
        dedup_hash="d" * 64,
        source_documents=[],
    )
    enriched = _enrich_brokerage_payload_from_statement({"positions": []}, stmt, [txn])
    prompt = get_parsing_prompt(document_kind="brokerage").lower()
    assert (
        enriched["transactions"] == enriched["events"]
        and parse_brokerage_positions(enriched, filename="moomoo-fallback.pdf")[0].asset_identifier
        == "Fullerton SGD Money Market Fund"
    )
    assert "extract both" in prompt and "no cash transactions occurred" in prompt
