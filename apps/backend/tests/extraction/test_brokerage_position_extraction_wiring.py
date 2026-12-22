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
from src.extraction.extension.brokerage_positions import (
    _parse_structured_positions,
    brokerage_currency_balances,
    looks_like_brokerage_document,
    parse_brokerage_positions,
)
from src.portfolio import BrokeragePositionImportService
from src.extraction.extension.prompts.statement import BROKERAGE_POSITIONS_PROMPT, SYSTEM_PROMPT, get_parsing_prompt
from src.extraction.extension.result_contract import build_statement_extraction_result
from src.extraction.extension.service import ExtractionService
from src.extraction.extension.statement_parsing import route_brokerage_for_review_if_present
from src.extraction.orm.layer2 import AtomicPosition
from src.extraction.orm.statement_summary import StatementSummary
from tests.factories import StatementSummaryFactory
from tests.statement_ingestion import execute_statement_ingestion as parse_statement_background
from tests.statement_ingestion import run_for


def _synthetic_moomoo_positions_payload():
    return {
        "institution": "Moomoo",
        "snapshot_date": "2026-06-30",
        "currency": "USD",
        "positions": [
            {"symbol": "ACME", "quantity": "10", "market_value": "100.00", "currency": "USD", "asset_type": "stock"},
            {"symbol": "GLOBEX", "quantity": "5", "market_value": "250.00", "currency": "USD", "asset_type": "stock"},
        ],
    }


def _synthetic_ibkr_multicurrency_payload():
    return {
        "institution": "Interactive Brokers",
        "snapshot_date": "2026-06-30",
        "positions": [
            {"symbol": "ACME", "quantity": "10", "market_value": "2124.00", "currency": "USD"},
            {"symbol": "GLOBEX", "quantity": "5", "market_value": "2276.00", "currency": "USD"},
            {"symbol": "INITECH", "quantity": "100", "market_value": "80500.00", "currency": "HKD"},
            {"symbol": "UMBRELLA", "quantity": "3", "market_value": "3810.00", "currency": "SGD"},
        ],
    }


@pytest.mark.parametrize(
    ("institution", "filename", "payload", "expected_prefix"),
    [
        ("Moomoo", "moomoo-positions-2506.png", {"institution": "Moomoo", "positions": []}, BROKERAGE_POSITIONS_PROMPT),
        ("DBS", "dbs-statement.png", {"institution": "DBS", "transactions": []}, SYSTEM_PROMPT),
    ],
)
async def test_B1_extract_financial_data_selects_prompt_by_document_kind(
    monkeypatch, institution, filename, payload, expected_prefix
):
    service, captured = ExtractionService(), {}
    service.api_key = "test-key"

    async def capture_prompt(*, messages, **kwargs):
        captured["prompt"] = messages[0]["content"][0]["text"]
        return payload

    monkeypatch.setattr(service, "_extract_json_with_model", capture_prompt)
    await service.extract_financial_data(
        file_content=b"\x89PNG\r\n",
        institution=institution,
        file_type="png",
        filename=filename,
    )
    assert captured["prompt"].startswith(expected_prefix)


async def test_B4_B6_moomoo_positions_table_extracts_and_imports(client, db, test_user, monkeypatch):
    fixture, statement_id, user_id, file_hash = (
        _synthetic_moomoo_positions_payload(),
        uuid4(),
        test_user.id,
        "b4-b6-moomoo-positions-table",
    )
    db.add(
        StatementSummaryFactory.build(
            id=statement_id,
            user_id=user_id,
            status=BankStatementStatus.PARSING,
            file_hash=file_hash,
            institution="Moomoo",
        )
    )
    await db.commit()

    async def fake_extract_slices(*_args, **_kwargs):
        return ([], None)

    async def fake_materialize(*args, **kwargs):
        source, session = args[1], kwargs["db"]
        summary = await session.get(StatementSummary, statement_id)
        summary.institution, summary.currency, summary.status, summary.confidence_score, summary.balance_validated = (
            "Moomoo",
            "USD",
            BankStatementStatus.PARSED,
            90,
            True,
        )
        summary.currency_balances = [{"currency": "USD", "opening": "350.00", "closing": "350.00"}]
        res = build_statement_extraction_result(
            source=source,
            file_type="pdf",
            statement=summary,
            transactions=[],
            provider_payload=fixture,
            model="fixture-model",
            provider="fixture-provider",
            method=ExtractionMethod.GOLDEN_FIXTURE,
            is_brokerage=True,
            evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
            positions=parse_brokerage_positions(fixture, filename=source.filename, institution="Moomoo"),
        )
        meta = {"is_brokerage": True}
        summary.extraction_metadata = meta
        doc = UploadedDocument(
            user_id=user_id,
            file_path="statements/moomoo-positions.pdf",
            file_hash=file_hash,
            original_filename="moomoo-positions-2506.pdf",
            document_type=DocumentType.BROKERAGE_STATEMENT,
            extraction_metadata=meta,
        )
        session.add(doc)
        await session.flush()
        summary.uploaded_document_id = doc.id
        await session.flush()
        return [res]

    monkeypatch.setattr(
        "src.extraction.extension.statement_parsing.ExtractionService.extract_document_slices", fake_extract_slices
    )
    monkeypatch.setattr(
        "src.extraction.extension.statement_parsing.ExtractionService.materialize_extracted_slices", fake_materialize
    )
    await parse_statement_background(
        job=ParseJob(
            statement_id=statement_id,
            run_id=await run_for(db, statement_id),
            filename="moomoo-positions-2506.pdf",
            institution="Moomoo",
            user_id=user_id,
            account_id=None,
            file_hash=file_hash,
            storage_key="statements/moomoo-positions.pdf",
        ),
        content=b"%PDF-1.7",
        session_maker=create_session_maker_from_db(db),
    )
    db.expire_all()
    refreshed = await db.get(StatementSummary, statement_id)
    assert len((await db.execute(select(AtomicPosition).where(AtomicPosition.user_id == user_id))).scalars().all()) == 0
    assert refreshed is not None and (refreshed.status, refreshed.stage1_status, refreshed.validation_error) == (
        BankStatementStatus.PARSED,
        Stage1Status.PENDING_REVIEW,
        None,
    )

    import_response = await client.post("/portfolio/brokerage-imports", json={"statement_id": str(statement_id)})
    assert import_response.status_code == 200, import_response.text
    db.expire_all()
    by_id = {
        row.asset_identifier: row
        for row in (await db.execute(select(AtomicPosition).where(AtomicPosition.user_id == user_id))).scalars().all()
    }
    assert len(by_id) == len(fixture["positions"])
    for spec in fixture["positions"]:
        row = by_id[spec["symbol"]]
        assert (row.market_value, row.quantity, row.currency, row.snapshot_date) == (
            Decimal(spec["market_value"]),
            Decimal(spec["quantity"]),
            spec["currency"],
            date(2026, 6, 30),
        )


async def test_B3_multicurrency_brokerage_and_nav_self_check(test_user, monkeypatch):
    payload = _synthetic_ibkr_multicurrency_payload()
    assert brokerage_currency_balances(payload, filename="ibkr-multicurrency-2506.pdf") == []

    service = ExtractionService()
    service.extract_financial_data = AsyncMock(return_value=payload)
    res = await service.parse_document(
        DocumentSource.resolve(path=Path("ibkr-multicurrency-2506.pdf"), content=b"%PDF-1.7"),
        institution="Interactive Brokers",
        user_id=test_user.id,
    )
    assert (
        res.transactions,
        res.evidence_type,
        res.period_start,
        res.period_end,
        res.balances,
        res.missing_required_facts,
    ) == ((), StatementEvidenceType.POSITION_SNAPSHOT, date(2026, 6, 30), date(2026, 6, 30), (), ())

    nav_payload = {
        **payload,
        "balances": [
            {"currency": "USD", "opening": "4400.00", "closing": "4400.00"},
            {"currency": "HKD", "opening": "80500.00", "closing": "80500.00"},
            {"currency": "SGD", "opening": "3810.00", "closing": "3810.00"},
        ],
    }
    service.extract_financial_data = AsyncMock(return_value=nav_payload)
    monkeypatch.setattr(
        "src.extraction.extension.service.validate_balance_per_currency",
        lambda _e: {
            "balance_valid": False,
            "balance_computable": True,
            "per_currency": [
                {"currency": "USD", "balance_valid": False, "expected_closing": "4400.00", "actual_closing": "4000.00"},
                {"currency": "HKD", "balance_valid": True},
            ],
        },
    )
    nav_res = await service.parse_document(
        DocumentSource.resolve(path=Path("ibkr-multicurrency-2506.pdf"), content=b"%PDF-1.7"),
        institution="Interactive Brokers",
        user_id=test_user.id,
    )
    assert (len(nav_res.balances), nav_res.balance_validated, bool(nav_res.review_reasons)) == (3, False, True)
    assert "USD" in nav_res.review_reasons[0] and "self-check failed" in nav_res.review_reasons[0].lower()
