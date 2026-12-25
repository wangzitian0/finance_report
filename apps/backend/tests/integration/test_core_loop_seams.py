from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

import pytest
from httpx import AsyncClient
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor.extension.service import AIAdvisorService
from src.composition import compose_statement_ingestion_use_case
from src.config import settings
from src.database import create_session_maker_from_db
from src.extraction import (
    BankStatementStatus,
    ParseJob,
    RunActorKind,
    RunHints,
    RunKind,
    RunState,
    RunTrigger,
    StatementIngestionStatus,
    create_run,
)
from src.extraction.extension import service as extraction_service_module
from src.extraction.extension.service import ExtractionService
from src.extraction.orm.statement_run import StatementRun
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.llm import ModelFailureKind
from src.llm.extension.agent import CallSite, model_call_failed
from src.reporting.extension import balance_sheet as bs_module
from tests.extraction._statement_run_helpers import Sleeps
from tests.factories import StatementSummaryFactory

pytestmark = pytest.mark.integration


def _pdf_bytes_for_statement() -> bytes:
    buf = BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 720, "DBS Bank Statement 2026-01-01 to 2026-01-31")
    pdf.drawString(72, 700, "Opening Balance: 100.00")
    pdf.drawString(72, 680, "2026-01-10 Coffee Shop 10.00")
    pdf.drawString(72, 660, "Closing Balance: 90.00")
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


async def test_seam2_real_extraction_service_transient_llm_error_triggers_auto_retry(
    db: AsyncSession, test_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ai_api_key", "test-key")
    monkeypatch.setattr(settings, "enable_ai_classification", False)
    pdf_bytes = _pdf_bytes_for_statement()
    file_hash = hashlib.sha256(pdf_bytes).hexdigest()
    statement = StatementSummaryFactory.build(
        id=uuid4(),
        user_id=test_user.id,
        account_id=None,
        file_hash=file_hash,
        institution="DBS",
        status=BankStatementStatus.PARSING,
    )
    db.add(statement)
    await db.flush()
    run = await create_run(
        db,
        statement_id=statement.id,
        user_id=test_user.id,
        kind=RunKind.EXTRACT,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.UPLOAD,
        hints=RunHints(),
    )
    await db.commit()

    calls = 0

    async def fake_complete_text(*_args, **_kwargs) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise model_call_failed(CallSite.EXTRACTION_STATEMENT, ModelFailureKind.RATE_LIMIT, "429 rate limited")
        return json.dumps(
            {
                "institution": "DBS",
                "account_last4": "1234",
                "currency": "SGD",
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "opening_balance": "100.00",
                "closing_balance": "90.00",
                "transactions": [
                    {
                        "date": "2026-01-10",
                        "description": "Coffee Shop",
                        "amount": "10.00",
                        "direction": "OUT",
                        "currency": "SGD",
                    }
                ],
            }
        )

    monkeypatch.setattr(extraction_service_module, "complete_text", fake_complete_text)

    sleeps = Sleeps()
    use_case = replace(
        compose_statement_ingestion_use_case(session_maker=create_session_maker_from_db(db)),
        extraction_service_factory=ExtractionService,
        sleep=sleeps,
    )
    job = ParseJob(
        statement_id=statement.id,
        run_id=run.id,
        filename="seam2.pdf",
        institution="DBS",
        user_id=test_user.id,
        account_id=None,
        file_hash=file_hash,
        storage_key="statements/seam2.pdf",
        request_id="req-seam2",
    )
    outcome = await use_case.execute(job, content=pdf_bytes)
    assert outcome.status is StatementIngestionStatus.COMPLETED
    assert len(sleeps.delays) == 1

    extract_runs = [
        r
        for r in (
            await db.execute(
                select(StatementRun)
                .where(StatementRun.statement_id == statement.id, StatementRun.kind == RunKind.EXTRACT)
                .order_by(StatementRun.seq)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    ]
    assert [r.state for r in extract_runs] == [RunState.FAILED, RunState.SUCCEEDED]
    assert extract_runs[1].trigger is RunTrigger.AUTO_RETRY


@pytest.mark.no_ledger_journey(reason="Review read error: nothing is posted")
async def test_seam3_review_endpoint_reports_unverifiable_text_layer_on_read_error(
    client: AsyncClient, db: AsyncSession, test_user
) -> None:
    statement = StatementSummaryFactory.build(
        id=uuid4(),
        user_id=test_user.id,
        account_id=None,
        file_hash=f"seam3-text-{uuid4()}",
        institution="DBS",
        status=BankStatementStatus.PARSED,
        balance_validated=True,
        validation_error="PDF text layer could not be read (RuntimeError); extracted from page images.",
    )
    db.add(statement)
    await db.commit()

    review_resp = await client.get(f"/statements/{statement.id}/review")
    assert review_resp.status_code == 200, review_resp.text
    assert "UNVERIFIABLE_TEXT_LAYER" in review_resp.json()["issue_codes"]

    stmt_resp = await client.get(f"/statements/{statement.id}")
    assert stmt_resp.status_code == 200, stmt_resp.text
    assert "UNVERIFIABLE_TEXT_LAYER" in stmt_resp.json()["issue_codes"]


@pytest.mark.known_invariant_gap(
    "statement_unavailable: cash flow answered 400: No FX rate available for USD/SGD",
    "articulation: balance sheet is not balanced (delta -135.00)",
    reason="The journey books a USD line with no market rate: the cash flow refuses the period, and the balance sheet "
    "answers with the USD account as 0.00, unbalanced, with a warning",
)
async def test_seam4_income_statement_forwards_fx_warnings_on_missing_unrealized_fx_rate(
    client: AsyncClient, db: AsyncSession, test_user
) -> None:
    usd_cash = Account(user_id=test_user.id, name="USD Cash", type=AccountType.ASSET, currency="USD")
    equity = Account(user_id=test_user.id, name="Owner Equity", type=AccountType.EQUITY, currency="SGD")
    db.add_all([usd_cash, equity])
    await db.flush()
    entry = JournalEntry(
        user_id=test_user.id,
        entry_date=date(2026, 1, 15),
        memo="USD capital",
        status=JournalEntryStatus.POSTED,
    )
    entry.lines = [
        JournalLine(
            account_id=usd_cash.id,
            direction=Direction.DEBIT,
            amount=Decimal("100.00"),
            currency="USD",
            fx_rate=Decimal("1.35"),
        ),
        JournalLine(account_id=equity.id, direction=Direction.CREDIT, amount=Decimal("135.00"), currency="SGD"),
    ]
    db.add(entry)
    await db.commit()

    resp = await client.get(
        "/reports/income-statement",
        params={"start_date": "2026-02-01", "end_date": "2026-02-28", "currency": "SGD"},
    )
    assert resp.status_code == 200, resp.text
    warnings = resp.json()["fx_warnings"]
    assert len(warnings) >= 1
    assert any(w.get("type") == "missing_fx_revaluation_partial_skip" for w in warnings)


@pytest.mark.no_ledger_journey(reason="Database failure of the report endpoints")
async def test_seam4_reports_return_503_without_raw_sql_leak_on_db_error(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_sql(*_args, **_kwargs):
        raise OperationalError("SELECT * FROM secret_internal_table", {}, Exception("connection dropped"))

    monkeypatch.setattr(bs_module, "_aggregate_balances_sql", fail_sql)
    bs_resp = await client.get(
        "/reports/balance-sheet",
        params={"as_of_date": "2026-02-28", "currency": "SGD"},
    )
    assert bs_resp.status_code == 503, bs_resp.text
    assert "secret_internal_table" not in bs_resp.text


@pytest.mark.no_ledger_journey(reason="Chat suggestion timeout")
async def test_seam4_chat_suggestions_degrades_to_200_on_timeout(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow_suggestions(*_args, **_kwargs):
        raise TimeoutError("advisor query timed out")

    monkeypatch.setattr(AIAdvisorService, "get_advisor_suggestions", slow_suggestions)
    resp = await client.get("/chat/suggestions", params={"include_structured": "true"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["suggestions"]
    assert payload["structured_suggestions"] == []
    assert payload["degraded"] is True
    assert payload["degraded_reason"] == "TimeoutError"
