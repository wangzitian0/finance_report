"""Multi-caliber reconciler, V1 page localization, targeted 2.5x splicing, and monotonic trace tests (#3302)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import fitz
import pytest
from sqlalchemy import select

from src.audit import TraceResult
from src.extraction import (
    BankStatementStatus,
    CaliberObservation,
    DocumentSource,
    ExtractionCaliber,
    ExtractionMethod,
    SourceProvenance,
    Stage1Status,
    StatementBalanceFact,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
    reconcile_caliber_observations,
    splice_targeted_page_rows,
    supports_reviewed_statement_envelope,
)
from src.composition import compose_statement_ingestion_use_case
from src.database import create_session_maker_from_db
from src.extraction.base.run_vocabulary import RunActorKind, RunKind, RunTrigger
from src.extraction.base.types import ParseJob, RunHints
from src.extraction.extension.extraction_trace import build_multi_caliber_extraction_traces
from src.extraction.extension.prompts.statement import (
    PARSING_PROMPT_TEMPLATE_VERSION,
    parsing_template_fingerprint,
)
from src.extraction.extension.reviewed_statement_envelope import StatementExtractionResultRecord
from src.extraction.extension.service import ExtractionService
from src.extraction.extension.statement_runs import create_run
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_run import StatementRun
from src.extraction.orm.statement_summary import StatementSummary


def _make_multipage_pdf(pages: int = 4) -> bytes:
    doc = fitz.open()
    for p in range(1, pages + 1):
        page = doc.new_page()
        page.insert_text((72, 72), f"MultiCaliber Bank Statement Page {p} of {pages}")
    data = doc.tobytes()
    doc.close()
    return data


@pytest.mark.no_db
def test_reconcile_caliber_detects_missing_page_rows_via_row_count() -> None:
    header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"currency": "SGD", "opening_balance": "100.00", "closing_balance": "200.00"},
        page_numbers=(1, 2),
    )
    rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "transactions": [
                {"page": 1, "date": "2026-01-01", "description": "R1", "amount": "100.00", "direction": "IN"}
            ]
        },
        page_numbers=(1, 2),
        row_page_numbers=(1,),
    )
    checkpoints = CaliberObservation(
        caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
        payload={
            "page_checkpoints": [
                {"page": 1, "carried_forward_balance": "200.00", "row_count": 1},
                {"page": 2, "carried_forward_balance": "200.00", "row_count": 1},
            ]
        },
        page_numbers=(1, 2),
    )
    verdict = reconcile_caliber_observations([header, rows, checkpoints], total_pages=2)
    assert verdict.agreed is False
    assert 2 in verdict.discrepancy_pages


async def test_multicaliber_four_page_end_to_end_persists_all_calibers_and_folds_confidence(
    db, test_user, tmp_path
) -> None:
    pdf_bytes = _make_multipage_pdf(4)
    doc = UploadedDocument(
        user_id=test_user.id,
        file_path="statements/four-page.pdf",
        file_hash=DocumentSource.resolve(path=Path("four-page.pdf"), content=pdf_bytes).content_hash,
        original_filename="four-page.pdf",
        document_type="bank_statement",
    )
    db.add(doc)
    await db.flush()
    stmt = StatementSummary(
        user_id=test_user.id,
        uploaded_document_id=doc.id,
        file_hash=doc.file_hash,
        institution="OCBC",
        status=BankStatementStatus.PARSING,
    )
    db.add(stmt)
    await db.flush()
    run = await create_run(
        db,
        statement_id=stmt.id,
        user_id=test_user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    await db.commit()

    recorded_renders: list[list[int]] = []
    service = ExtractionService()
    service.api_key = "test-key"
    service.multimodal_model = "test-vision-model"
    orig_render_targeted = service._render_pdf_targeted_pages

    def spy_render_targeted(content: bytes, page_numbers, *, scale=None):
        recorded_renders.append(list(page_numbers))
        assert scale == 2.5
        return orig_render_targeted(content, page_numbers, scale=scale)

    async def fake_model(*, messages, model, **kwargs):
        text = messages[0]["content"][0]["text"]
        if "HEADER & BALANCES CHECK ONLY" in text or "STAGE 1 — DOCUMENT METADATA" in text:
            return {
                "institution": "OCBC",
                "account_last4": "4321",
                "currency": "SGD",
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "opening_balance": "1000.00",
                "closing_balance": "1300.00",
            }
        if "PAGE CHECKPOINTS CALIBER ONLY" in text:
            all_checkpoints = [
                {"page": 1, "carried_forward_balance": "1100.00", "row_count": 1},
                {"page": 2, "carried_forward_balance": "1200.00", "row_count": 1},
                {"page": 3, "carried_forward_balance": "1250.00", "row_count": 1},
                {"page": 4, "carried_forward_balance": "1300.00", "row_count": 1},
            ]
            if "(pages 1, 2, 3 " in text:
                return {"page_checkpoints": all_checkpoints[:3]}
            if "(pages 4 " in text:
                return {"page_checkpoints": all_checkpoints[3:]}
            return {"page_checkpoints": all_checkpoints}
        if "TARGETED PAGE VERIFICATION" in text:
            return {
                "transactions": [
                    {
                        "page": 3,
                        "date": "2026-01-18",
                        "description": "P3 Deposit Corrected",
                        "amount": "50.00",
                        "direction": "IN",
                        "currency": "SGD",
                    }
                ]
            }
        all_txns = [
            {"page": 1, "date": "2026-01-02", "description": "P1 Deposit", "amount": "100.00", "direction": "IN"},
            {"page": 2, "date": "2026-01-10", "description": "P2 Deposit", "amount": "100.00", "direction": "IN"},
            {
                "page": 3,
                "date": "2026-01-18",
                "description": "P3 Wrong Sign",
                "amount": "50.00",
                "direction": "OUT",
            },
            {"page": 4, "date": "2026-01-25", "description": "P4 Deposit", "amount": "50.00", "direction": "IN"},
        ]
        if "PARTIAL DOCUMENT (1/2):" in text:
            part_txns = all_txns[:3]
        elif "PARTIAL DOCUMENT (2/2):" in text:
            part_txns = all_txns[3:]
        else:
            part_txns = all_txns
        return {
            "institution": "OCBC",
            "account_last4": "4321",
            "currency": "SGD",
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "transactions": part_txns,
        }

    service._render_pdf_targeted_pages = spy_render_targeted
    service._extract_json_with_model = AsyncMock(side_effect=fake_model)

    from dataclasses import replace

    async def load_bytes(_key: str) -> bytes:
        return pdf_bytes

    maker = create_session_maker_from_db(db)
    use_case = replace(
        compose_statement_ingestion_use_case(session_maker=maker),
        content_loader=load_bytes,
        extraction_service_factory=lambda: service,
    )
    outcome = await use_case.execute(
        ParseJob(
            statement_id=stmt.id,
            user_id=test_user.id,
            run_id=run.id,
            storage_key=doc.file_path,
            file_hash=doc.file_hash,
            filename="four-page.pdf",
            institution="OCBC",
            account_id=None,
        ),
        content=pdf_bytes,
    )
    assert outcome.transactions_count == 4
    assert recorded_renders == [[1, 3]]

    stmt_id, run_id = stmt.id, run.id
    db.expire_all()
    records = (
        (
            await db.execute(
                select(StatementExtractionResultRecord).where(StatementExtractionResultRecord.statement_id == stmt_id)
            )
        )
        .scalars()
        .all()
    )
    assert {r.caliber for r in records} == {
        ExtractionCaliber.HEADER_SUMMARY,
        ExtractionCaliber.LINE_ITEMS,
        ExtractionCaliber.PAGE_CHECKPOINTS,
        ExtractionCaliber.TARGETED_PAGE,
        ExtractionCaliber.RECONCILED,
    }
    assert all(r.run_id == run_id for r in records)

    refreshed_stmt = await db.get(StatementSummary, stmt_id)
    refreshed_run = await db.get(StatementRun, run_id)
    assert refreshed_stmt is not None and refreshed_run is not None
    reconciled_rec = next(r for r in records if r.caliber is ExtractionCaliber.RECONCILED)
    line_items_rec = next(r for r in records if r.caliber is ExtractionCaliber.LINE_ITEMS)
    assert [t["direction"] for t in line_items_rec.payload["transactions"]] == [
        t["direction"] for t in reconciled_rec.payload["transactions"]
    ]
    assert refreshed_stmt.current_extraction_result_id == reconciled_rec.id
    assert refreshed_run.extraction_result_id == reconciled_rec.id
    assert refreshed_stmt.balance_validated is True
    assert refreshed_stmt.confidence_score is not None and refreshed_stmt.confidence_score >= 95
    assert refreshed_stmt.status == BankStatementStatus.PARSED
    assert refreshed_stmt.stage1_status == Stage1Status.PENDING_REVIEW


@pytest.mark.no_db
def test_reconcile_caliber_evaluates_multi_account_and_brokerage_position_arithmetic() -> None:
    multi_header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"institution": "Carson Bank"},
        page_numbers=(1, 2),
    )
    multi_rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "accounts": [
                {
                    "account_last4": "1111",
                    "currency": "USD",
                    "opening_balance": "100.00",
                    "closing_balance": "150.00",
                    "transactions": [{"date": "2026-01-05", "amount": "50.00", "direction": "IN"}],
                },
                {
                    "account_last4": "2222",
                    "currency": "USD",
                    "opening_balance": "200.00",
                    "closing_balance": "300.00",
                    "transactions": [{"date": "2026-01-06", "amount": "25.00", "direction": "IN"}],
                },
            ]
        },
        page_numbers=(1, 2),
    )
    multi_verdict = reconcile_caliber_observations([multi_header, multi_rows], total_pages=2)
    assert multi_verdict.agreed is False
    assert any("2222" in reason for reason in multi_verdict.review_reasons)

    bad_pos = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "total_nav": "1000.00",
            "positions": [{"symbol": "AAPL", "quantity": "10", "price": "190.00", "market_value": "500.00"}],
        },
        page_numbers=(1,),
    )
    bad_verdict = reconcile_caliber_observations([bad_pos], total_pages=1, is_brokerage=True)
    assert bad_verdict.agreed is False
    assert bad_verdict.header_closing_match is False
    assert any("AAPL" in r or "NAV" in r for r in bad_verdict.review_reasons)

    good_pos = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "total_nav": "1900.25",
            "positions": [{"symbol": "AAPL", "quantity": "10", "price": "190.025", "market_value": "1900.25"}],
        },
        page_numbers=(1,),
    )
    good_verdict = reconcile_caliber_observations([good_pos], total_pages=1, is_brokerage=True)
    assert good_verdict.agreed is True
    assert good_verdict.header_closing_match is True


@pytest.mark.no_db
def test_reconcile_caliber_observations_normalizes_positive_credit_card_balances() -> None:
    """Positive balance-owed credit-card calibers (like Liberty National Bank) agree without false mismatch."""
    header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={
            "institution": "Liberty National Bank",
            "currency": "USD",
            "opening_balance": "1847.32",
            "closing_balance": "9532.91",
        },
        page_numbers=(1, 4),
    )
    rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "currency": "USD",
            "opening_balance": "1847.32",
            "closing_balance": "9532.91",
            "transactions": [
                {
                    "page": 3,
                    "date": "2025-09-12",
                    "description": "REWARDS REDEMPTION",
                    "amount": "13.84",
                    "direction": "IN",
                },
                {
                    "page": 3,
                    "date": "2025-09-01",
                    "description": "PURCHASES TOTAL",
                    "amount": "7699.43",
                    "direction": "OUT",
                },
            ],
        },
        page_numbers=(1, 2, 3, 4),
        row_page_numbers=(3, 3),
    )
    checkpoints = CaliberObservation(
        caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
        payload={
            "page_checkpoints": [
                {"page": 1, "opening_balance": "1847.32", "carried_forward_balance": "9532.91", "row_count": 0},
                {"page": 2, "opening_balance": None, "carried_forward_balance": None, "row_count": 0},
                {"page": 3, "opening_balance": None, "carried_forward_balance": None, "row_count": 2},
                {"page": 4, "opening_balance": None, "carried_forward_balance": None, "row_count": 0},
            ]
        },
        page_numbers=(1, 2, 3, 4),
    )

    verdict = reconcile_caliber_observations([header, rows, checkpoints], total_pages=4, is_credit_card=True)
    assert verdict.agreed is True
    assert verdict.header_closing_match is True
    assert verdict.header_vs_rows_meta_match is not False
    assert verdict.checkpoint_breaks == ()
    assert verdict.review_reasons == ()

    # Mixed sign between header (+9532.91 owed) and normalized rows (-9532.91) still agrees on magnitude.
    mixed_rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "currency": "USD",
            "opening_balance": "-1847.32",
            "closing_balance": "-9532.91",
            "transactions": rows.payload["transactions"],
        },
        page_numbers=(1, 2, 3, 4),
        row_page_numbers=(3, 3),
    )
    mixed_verdict = reconcile_caliber_observations(
        [header, mixed_rows, checkpoints], total_pages=4, is_credit_card=True
    )
    assert mixed_verdict.agreed is True
    assert mixed_verdict.header_closing_match is True

    # Genuine magnitude discrepancy still disagrees.
    bad_rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "currency": "USD",
            "opening_balance": "1847.32",
            "closing_balance": "-5838.27",
            "transactions": rows.payload["transactions"],
        },
        page_numbers=(1, 2, 3, 4),
        row_page_numbers=(3, 3),
    )
    bad_verdict = reconcile_caliber_observations([header, bad_rows, checkpoints], total_pages=4, is_credit_card=True)
    assert bad_verdict.agreed is False
