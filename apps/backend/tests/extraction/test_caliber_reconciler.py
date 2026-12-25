"""Multi-caliber reconciler, V1 page localization, targeted 2.5x splicing, and monotonic trace tests (#3302)."""

from __future__ import annotations

from dataclasses import replace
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
def test_caliber_result_preserves_reconciled_digest_and_separates_calibers() -> None:
    kwargs = dict(
        producer_version="extractor:glm-5.3-flash",
        source_content_digest="a" * 64,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="DBS",
        account_last4="1234",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        balances=(),
        transactions=(),
        positions=(),
        confidence=Decimal("0.60"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.LIVE_LLM,
            provider="zai",
            model="glm-5.3-flash",
        ),
        statement_currency="SGD",
    )
    reconciled_default = StatementExtractionResult.create(**kwargs)
    assert "caliber" not in reconciled_default.to_payload()
    assert "page_numbers" not in reconciled_default.to_payload()

    header = StatementExtractionResult.create(**kwargs, caliber=ExtractionCaliber.HEADER_SUMMARY, page_numbers=(1, 4))
    line_items = StatementExtractionResult.create(
        **kwargs, caliber=ExtractionCaliber.LINE_ITEMS, page_numbers=(1, 2, 3, 4)
    )
    checkpoints = StatementExtractionResult.create(
        **kwargs, caliber=ExtractionCaliber.PAGE_CHECKPOINTS, page_numbers=(1, 2, 3, 4)
    )
    targeted = StatementExtractionResult.create(**kwargs, caliber=ExtractionCaliber.TARGETED_PAGE, page_numbers=(3,))

    ids = {r.result_id for r in (reconciled_default, header, line_items, checkpoints, targeted)}
    digests = {r.content_digest for r in (reconciled_default, header, line_items, checkpoints, targeted)}
    assert len(ids) == 5 and len(digests) == 5
    for rec in (reconciled_default, header, line_items, checkpoints, targeted):
        assert StatementExtractionResult.from_payload(rec.to_payload()) == rec

    bad_payload = {**targeted.to_payload(), "page_numbers": [True]}
    with pytest.raises(ValueError, match="page_numbers entries must be int"):
        StatementExtractionResult.from_payload(bad_payload)


@pytest.mark.no_db
def test_reconcile_caliber_observations_pinpoints_checkpoint_break_and_splices() -> None:
    header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={
            "institution": "OCBC",
            "currency": "SGD",
            "opening_balance": "1000.00",
            "closing_balance": "1300.00",
        },
        page_numbers=(1, 4),
    )
    rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "transactions": [
                {"page": 1, "date": "2026-01-02", "description": "P1 Dep", "amount": "100.00", "direction": "IN"},
                {"page": 2, "date": "2026-01-10", "description": "P2 Dep", "amount": "100.00", "direction": "IN"},
                {"page": 3, "date": "2026-01-18", "description": "P3 Misread", "amount": "50.00", "direction": "OUT"},
                {"page": 4, "date": "2026-01-25", "description": "P4 Dep", "amount": "50.00", "direction": "IN"},
            ]
        },
        page_numbers=(1, 2, 3, 4),
        row_page_numbers=(1, 2, 3, 4),
    )
    checkpoints = CaliberObservation(
        caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
        payload={
            "page_checkpoints": [
                {"page": 1, "carried_forward_balance": "1100.00", "row_count": 1},
                {"page": 2, "carried_forward_balance": "1200.00", "row_count": 1},
                {"page": 3, "carried_forward_balance": "1250.00", "row_count": 1},
                {"page": 4, "carried_forward_balance": "1300.00", "row_count": 1},
            ]
        },
        page_numbers=(1, 2, 3, 4),
    )

    verdict = reconcile_caliber_observations([header, rows, checkpoints], total_pages=4)
    assert verdict.agreed is False
    assert verdict.discrepancy_pages == (3,)
    assert len(verdict.checkpoint_breaks) == 1
    assert verdict.checkpoint_breaks[0].page_numbers == (3,)
    assert verdict.checkpoint_breaks[0].expected_delta == Decimal("100.00")

    targeted = {
        "transactions": [
            {"page": 3, "date": "2026-01-18", "description": "P3 Fixed", "amount": "50.00", "direction": "IN"}
        ]
    }
    spliced_payload, spliced_pages = splice_targeted_page_rows(
        rows.payload,
        rows.row_page_numbers,
        targeted_payload=targeted,
        targeted_pages=(3,),
    )
    assert spliced_pages == (1, 2, 3, 4)
    repaired_rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload=spliced_payload,
        page_numbers=(1, 2, 3, 4),
        row_page_numbers=spliced_pages,
    )
    fixed_verdict = reconcile_caliber_observations([header, repaired_rows, checkpoints], total_pages=4)
    assert fixed_verdict.agreed is True
    assert fixed_verdict.discrepancy_pages == ()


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


@pytest.mark.no_db
def test_a_miscounted_page_does_not_narrow_the_reread_of_a_balance_mismatch() -> None:
    """A row count says nothing about where money is wrong: the reread still covers the pages of the gap."""
    header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"currency": "SGD", "opening_balance": "100.00", "closing_balance": "400.00"},
        page_numbers=(1, 2),
    )
    rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "transactions": [
                {"page": 1, "date": "2026-01-01", "description": "R1", "amount": "100.00", "direction": "IN"},
                {"page": 2, "date": "2026-01-02", "description": "R2", "amount": "130.00", "direction": "IN"},
            ]
        },
        page_numbers=(1, 2),
        row_page_numbers=(1, 2),
    )
    checkpoints = CaliberObservation(
        caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
        payload={"page_checkpoints": [{"page": 1, "row_count": 3}, {"page": 2, "row_count": 1}]},
        page_numbers=(1, 2),
    )
    verdict = reconcile_caliber_observations([header, rows, checkpoints], total_pages=2)
    assert verdict.discrepancy_pages == (1, 2)


@pytest.mark.no_db
def test_the_page_limit_never_drops_a_miscounted_page_for_a_guess() -> None:
    header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"currency": "SGD", "opening_balance": "100.00", "closing_balance": "900.00"},
        page_numbers=tuple(range(1, 9)),
    )
    rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "transactions": [
                {"page": page, "date": "2026-01-01", "description": f"R{page}", "amount": amount, "direction": "IN"}
                for page, amount in ((1, "100.00"), (7, "30.00"))
            ]
        },
        page_numbers=tuple(range(1, 9)),
        row_page_numbers=(1, 7),
    )
    checkpoints = CaliberObservation(
        caliber=ExtractionCaliber.PAGE_CHECKPOINTS,
        payload={"page_checkpoints": [{"page": 7, "row_count": 2}]},
        page_numbers=tuple(range(1, 9)),
    )
    verdict = reconcile_caliber_observations([header, rows, checkpoints], total_pages=8)
    assert 7 in verdict.discrepancy_pages and len(verdict.discrepancy_pages) == 5


@pytest.mark.no_db
def test_prompt_template_fingerprint_pinned_to_v8() -> None:
    assert PARSING_PROMPT_TEMPLATE_VERSION == "8"
    assert len(parsing_template_fingerprint()) == 64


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
    # The reading is proven, so it goes into the books without a click.
    assert refreshed_stmt.status == BankStatementStatus.APPROVED


async def _read_pages(db, test_user, pages: int, fake_model) -> tuple[StatementSummary, StatementRun, int]:
    """Read a PDF of that many pages with the model's answers: the statement, its finished run, the number of rows."""
    pdf_bytes = _make_multipage_pdf(pages)
    doc = UploadedDocument(
        user_id=test_user.id,
        file_path="statements/pages.pdf",
        file_hash=DocumentSource.resolve(path=Path("pages.pdf"), content=pdf_bytes).content_hash,
        original_filename="pages.pdf",
        document_type="bank_statement",
    )
    db.add(doc)
    await db.flush()
    stmt = StatementSummary(
        user_id=test_user.id,
        uploaded_document_id=doc.id,
        file_hash=doc.file_hash,
        institution="Example Bank",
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

    service = ExtractionService()
    service.api_key = "test-key"
    service.multimodal_model = "test-vision-model"
    service._extract_json_with_model = AsyncMock(side_effect=fake_model)

    async def load_bytes(_key: str) -> bytes:
        return pdf_bytes

    use_case = replace(
        compose_statement_ingestion_use_case(session_maker=create_session_maker_from_db(db)),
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
            filename="pages.pdf",
            institution="Example Bank",
            account_id=None,
        ),
        content=pdf_bytes,
    )
    statement_id, run_id = stmt.id, run.id
    db.expire_all()
    statement, finished = await db.get(StatementSummary, statement_id), await db.get(StatementRun, run_id)
    assert statement is not None and finished is not None
    return statement, finished, outcome.transactions_count


HEADER = {
    "institution": "Example Bank",
    "account_last4": "4321",
    "currency": "SGD",
    "period_start": "2026-01-01",
    "period_end": "2026-01-31",
    "opening_balance": "1000.00",
    "closing_balance": "1200.00",
}


@pytest.mark.parametrize(
    "page_one_count,reread_rows,page_four_names,key,gets_account,candidate",
    [
        pytest.param(2, 2, (1, 2, 3, 4), "page", True, True, id="pages-the-call-did-not-receive-are-ignored"),
        pytest.param(3, 2, (4,), "page", True, True, id="an-outvoted-count-holds-nothing-back"),
        pytest.param(3, 1, (4,), "page", False, False, id="a-reread-that-differs-keeps-the-break"),
        pytest.param(3, 1, (4,), "page_number", False, False, id="entries-keyed-page_number-are-read"),
        pytest.param(2, 2, (1,), "page", False, False, id="a-call-that-names-none-of-its-pages-is-not-agreement"),
    ],
)
async def test_a_page_checkpoint_count_does_not_withhold_the_account_of_a_reconciled_statement(
    db,
    test_user,
    page_one_count: int,
    reread_rows: int,
    page_four_names: tuple[int, ...],
    key: str,
    gets_account: bool,
    candidate: bool,
) -> None:
    """The model's row counts are the weakest evidence: they must not hold back an account that the rows prove."""
    rows = [
        {"page": page, "date": day, "description": text, "amount": amount, "direction": direction}
        for page, day, text, amount, direction in (
            (1, "2026-01-02", "Deposit A", "100.00", "IN"),
            (1, "2026-01-03", "Deposit B", "50.00", "IN"),
            (2, "2026-01-10", "Deposit C", "100.00", "IN"),
            (3, "2026-01-18", "Fee D", "50.00", "OUT"),
        )
    ]
    counts = [{key: page, "row_count": count} for page, count in ((1, page_one_count), (2, 1), (3, 1))]

    async def fake_model(*, messages, model, **kwargs):
        text = messages[0]["content"][0]["text"]
        if "PAGE CHECKPOINTS CALIBER ONLY" in text:
            if "(pages 1, 2, 3 " in text:
                return {"page_checkpoints": counts}
            return {"page_checkpoints": [{key: page, "row_count": 0} for page in page_four_names]}
        if "TARGETED PAGE VERIFICATION" in text:
            return {"transactions": rows[:reread_rows]}
        if "PARTIAL DOCUMENT (1/2):" in text:
            return {**HEADER, "transactions": rows}
        if "PARTIAL DOCUMENT (2/2):" in text:
            return {**HEADER, "transactions": []}
        return dict(HEADER)

    refreshed, finished, row_count = await _read_pages(db, test_user, 4, fake_model)

    assert row_count == 4
    assert refreshed.balance_validated is True
    assert (refreshed.account_id is not None) is gets_account
    assert finished.result_summary["auto_approve_candidate"] is candidate


def _day(day: str, amount: str, direction: str, balance: str | None = None) -> dict:
    return {"date": day, "description": "ROW", "amount": amount, "direction": direction, "balance_after": balance}


ONE_BALANCE_A_DAY = [
    _day("2026-01-05", "300.00", "IN", "1250.00"),
    _day("2026-01-05", "50.00", "OUT"),
    _day("2026-01-09", "50.00", "OUT", "1200.00"),
]


@pytest.mark.parametrize(
    "rows,closing,closing_of_the_rows,candidate",
    [
        pytest.param([], "1000.00", "1000.00", True, id="an-account-at-rest"),
        pytest.param([], "1200.00", "1200.00", False, id="no-row-explains-the-balances"),
        pytest.param([], "1000.00", "1200.00", False, id="the-two-readings-disagree"),
        pytest.param(ONE_BALANCE_A_DAY, "1200.00", "1200.00", True, id="one-balance-a-day"),
    ],
)
async def test_a_statement_that_adds_up_waits_for_nobody(
    db, test_user, rows: list[dict], closing: str, closing_of_the_rows: str, candidate: bool
) -> None:
    async def fake_model(*, messages, model, **kwargs):
        if "TRANSACTION ROWS EXTRACTION" in messages[0]["content"][0]["text"]:
            return {**HEADER, "closing_balance": closing_of_the_rows, "transactions": rows}
        return {**HEADER, "closing_balance": closing, "transactions": rows}

    statement, finished, _ = await _read_pages(db, test_user, 1, fake_model)

    assert finished.result_summary["auto_approve_candidate"] is candidate
    assert (statement.validation_error is None) is candidate


@pytest.mark.no_db
def test_multi_caliber_trace_fold_is_strictly_monotonic() -> None:
    kwargs = dict(
        producer_version="extractor:glm-5.3-flash",
        source_content_digest="b" * 64,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="DBS",
        account_last4="9999",
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        balances=(StatementBalanceFact("SGD", Decimal("100.00"), Decimal("100.00")),),
        transactions=(),
        positions=(),
        confidence=Decimal("0.90"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.LIVE_LLM,
            provider="zai",
            model="glm-5.3-flash",
        ),
        statement_currency="SGD",
    )
    reconciled = StatementExtractionResult.create(**kwargs)
    calibers = [
        StatementExtractionResult.create(**kwargs, caliber=ExtractionCaliber.HEADER_SUMMARY, page_numbers=(1, 4)),
        StatementExtractionResult.create(**kwargs, caliber=ExtractionCaliber.LINE_ITEMS, page_numbers=(1, 2, 3, 4)),
        StatementExtractionResult.create(
            **kwargs, caliber=ExtractionCaliber.PAGE_CHECKPOINTS, page_numbers=(1, 2, 3, 4)
        ),
        StatementExtractionResult.create(**kwargs, caliber=ExtractionCaliber.TARGETED_PAGE, page_numbers=(2,)),
    ]
    now = datetime.now(UTC)
    uid = uuid4()
    scores: list[Decimal] = []
    for k in range(1, len(calibers) + 1):
        records, _, _ = build_multi_caliber_extraction_traces(
            reconciled,
            user_id=uid,
            execution_id=f"monotonic:{k}",
            occurred_at=now,
            caliber_results=calibers[:k],
        )
        decision = records[-1]
        assert decision.score is not None
        scores.append(decision.score.value)
        if k >= 2:
            assert decision.result is TraceResult.AUTHORITATIVE
    assert scores[0] < scores[1] < scores[2] < scores[3]


@pytest.mark.no_db
def test_multi_caliber_trace_holds_review_when_review_reasons_present() -> None:
    """Balanced results with non-empty review_reasons remain REVIEW and eligible for envelope review."""
    kwargs = dict(
        producer_version="extractor:glm-5.3-flash",
        source_content_digest="c" * 64,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="Liberty National Bank",
        account_last4="9999",
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        balances=(StatementBalanceFact("USD", Decimal("100.00"), Decimal("100.00")),),
        transactions=(),
        positions=(),
        confidence=Decimal("0.80"),
        balance_validated=True,
        warnings=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.LIVE_LLM,
            provider="zai",
            model="glm-5.3-flash",
        ),
        statement_currency="USD",
    )
    reconciled = StatementExtractionResult.create(**kwargs, review_reasons=("Page 2 carry-forward mismatch",))
    calibers = [
        StatementExtractionResult.create(
            **kwargs, caliber=ExtractionCaliber.HEADER_SUMMARY, page_numbers=(1, 2), review_reasons=()
        ),
        StatementExtractionResult.create(
            **kwargs, caliber=ExtractionCaliber.LINE_ITEMS, page_numbers=(1, 2), review_reasons=()
        ),
    ]
    records, _, _ = build_multi_caliber_extraction_traces(
        reconciled,
        user_id=uuid4(),
        execution_id="disagreement:review",
        occurred_at=datetime.now(UTC),
        caliber_results=calibers,
    )
    decision = records[-1]
    assert decision.result is TraceResult.REVIEW
    assert supports_reviewed_statement_envelope(reconciled, promoted_authoritative=False) is True


@pytest.mark.no_db
def test_splice_targeted_page_rows_preserves_multi_page_order_for_non_contiguous_pages() -> None:
    base_payload = {
        "transactions": [
            {"page": 1, "date": "2026-01-01", "description": "P1", "amount": "10.00", "direction": "IN"},
            {"page": 2, "date": "2026-01-05", "description": "P2_old", "amount": "20.00", "direction": "IN"},
            {"page": 3, "date": "2026-01-10", "description": "P3", "amount": "30.00", "direction": "IN"},
            {"page": 4, "date": "2026-01-15", "description": "P4", "amount": "40.00", "direction": "IN"},
            {"page": 5, "date": "2026-01-20", "description": "P5_old", "amount": "50.00", "direction": "IN"},
        ]
    }
    targeted_payload = {
        "transactions": [
            {"page": 5, "date": "2026-01-20", "description": "P5_new", "amount": "55.00", "direction": "IN"},
            {"page": 2, "date": "2026-01-05", "description": "P2_new", "amount": "25.00", "direction": "IN"},
        ]
    }
    spliced, pages = splice_targeted_page_rows(
        base_payload,
        (1, 2, 3, 4, 5),
        targeted_payload=targeted_payload,
        targeted_pages=(2, 5),
    )
    assert [row["description"] for row in spliced["transactions"]] == ["P1", "P2_new", "P3", "P4", "P5_new"]
    assert pages == (1, 2, 3, 4, 5)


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


@pytest.mark.no_db
def test_reconcile_caliber_balanceless_continuous_chain_omits_fallback_discrepancy_pages() -> None:
    """Unprinted opening/closing without meta or chain breaks omit targeted pages and skip full retry."""
    header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"institution": "CMB", "currency": "CNY", "opening_balance": None, "closing_balance": None},
        page_numbers=(1, 2, 3, 6),
    )
    rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "currency": "CNY",
            "transactions": [
                {"page": 1, "date": "2025-02-01", "amount": "100.00", "direction": "IN", "balance_after": "200.00"},
                {"page": 2, "date": "2025-02-02", "amount": "50.00", "direction": "OUT", "balance_after": "150.00"},
            ],
        },
        page_numbers=(1, 2, 3, 4, 5, 6),
        row_page_numbers=(1, 2),
    )
    verdict = reconcile_caliber_observations([header, rows], total_pages=6)
    assert verdict.agreed is False
    assert verdict.header_closing_match is None
    assert verdict.discrepancy_pages == ()
    assert verdict.should_retry_full_extraction is False

    # Multi-account balanceless continuous chains behave the same way.
    multi_header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"institution": "Silk Road Banking"},
        page_numbers=(1, 2, 3, 5),
    )
    multi_rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "accounts": [
                {
                    "account_last4": "9838",
                    "currency": "HKD",
                    "transactions": [
                        {"date": "2025-09-01", "amount": "100.00", "direction": "IN", "balance_after": "200.00"}
                    ],
                },
                {
                    "account_last4": "2002",
                    "currency": "USD",
                    "transactions": [
                        {"date": "2025-09-20", "amount": "50.00", "direction": "OUT", "balance_after": "150.00"}
                    ],
                },
            ]
        },
        page_numbers=(1, 2, 3, 4, 5),
    )
    multi_verdict = reconcile_caliber_observations([multi_header, multi_rows], total_pages=5)
    assert multi_verdict.agreed is False
    assert multi_verdict.header_closing_match is None
    assert multi_verdict.discrepancy_pages == ()
    assert multi_verdict.should_retry_full_extraction is False

    # Genuine mismatch or chain break triggers should_retry_full_extraction and non-empty discrepancy_pages.
    mismatch_header = CaliberObservation(
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        payload={"institution": "CMB", "currency": "CNY", "opening_balance": "100.00", "closing_balance": "500.00"},
        page_numbers=(1, 6),
    )
    mismatch_verdict = reconcile_caliber_observations([mismatch_header, rows], total_pages=6)
    assert mismatch_verdict.header_closing_match is False
    assert mismatch_verdict.should_retry_full_extraction is True
    assert mismatch_verdict.discrepancy_pages != ()

    broken_rows = CaliberObservation(
        caliber=ExtractionCaliber.LINE_ITEMS,
        payload={
            "currency": "CNY",
            "transactions": [
                {"page": 1, "date": "2025-02-01", "amount": "100.00", "direction": "IN", "balance_after": "200.00"},
                {"page": 2, "date": "2025-02-02", "amount": "50.00", "direction": "OUT", "balance_after": "999.00"},
            ],
        },
        page_numbers=(1, 2),
        row_page_numbers=(1, 2),
    )
    broken_verdict = reconcile_caliber_observations([header, broken_rows], total_pages=6)
    assert broken_verdict.chain_break_index == 1
    assert broken_verdict.should_retry_full_extraction is True
    assert broken_verdict.discrepancy_pages == (2,)
