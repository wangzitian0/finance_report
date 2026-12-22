from __future__ import annotations

import asyncio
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
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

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
from src.reconciliation import ClassificationStatus, RuleType
from src.extraction.extension import service as extraction_service_module
from src.extraction.extension.service import ExtractionService
from src.extraction.orm.layer2 import AtomicTransaction
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.extraction.orm.statement_run import StatementRun
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.llm import ModelFailureKind
from src.llm.extension.agent import CallSite, model_call_failed
from src.reconciliation.extension.review_queue import _get_locked_pending_match
from src.reconciliation.orm.reconciliation import ReconciliationMatch, ReconciliationStatus
from src.reporting.extension import balance_sheet as bs_module
from src.reporting.extension import income_statement as is_module
from tests.api._statement_router_fixtures import add_txn, create_statement_with_bank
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


async def test_seam1_edit_accept_posts_on_approval_and_rejects_duplicate_feedback(
    client: AsyncClient, db: AsyncSession, test_user
) -> None:
    test_user.ai_settings = {"auto_accept_ai_suggestions": False}
    statement, bank = await create_statement_with_bank(
        db, test_user.id, "seam1_edit_accept_hash", closing="85.00", confidence=88
    )
    txn = await add_txn(
        db, statement, txn_date=date(2025, 1, 10), description="Cold Storage", amount=Decimal("15.00"), direction="OUT"
    )
    rule = ClassificationRule(
        user_id=test_user.id,
        created_by=test_user.id,
        rule_name=f"seam1-rule-{uuid4()}",
        version_number=1,
        effective_date=date(2025, 1, 1),
        rule_type=RuleType.ML_MODEL,
        rule_config={},
    )
    db.add(rule)
    await db.flush()
    draft = TransactionClassification(
        atomic_txn_id=txn.id,
        rule_version_id=rule.id,
        account_id=None,
        tags={"category": "DINING", "reason": "initial"},
        confidence_score=72,
        status=ClassificationStatus.DRAFT,
    )
    db.add(draft)
    await db.commit()

    fb_resp = await client.post(
        "/statements/classification-feedback",
        json={
            "suggestion_id": str(draft.id),
            "action": "edit_accept",
            "corrected_value": {"value": "groceries"},
        },
    )
    assert fb_resp.status_code == 201, fb_resp.text
    assert fb_resp.json()["effect"] == "corrected"

    approve_resp = await client.post(f"/statements/{statement.id}/approvals")
    assert approve_resp.status_code == 200, approve_resp.text
    assert approve_resp.json()["journal_entries_created"] >= 1

    entry = (
        await db.execute(
            select(JournalEntry).where(JournalEntry.source_id == txn.id).options(selectinload(JournalEntry.lines))
        )
    ).scalar_one()
    assert entry.status is JournalEntryStatus.POSTED
    counter_ids = [line.account_id for line in entry.lines if line.account_id != bank.id]
    counter_names = set((await db.execute(select(Account.name).where(Account.id.in_(counter_ids)))).scalars())
    assert counter_names == {"Expense - Groceries"}

    dup_resp = await client.post(
        "/statements/classification-feedback",
        json={"suggestion_id": str(draft.id), "action": "accept"},
    )
    assert dup_resp.status_code == 409, dup_resp.text
    detail = dup_resp.json()["detail"]
    assert isinstance(detail, dict), detail
    assert detail.get("status") == ClassificationStatus.APPLIED.value


@pytest.mark.no_ledger_journey(reason="Parse retry: nothing is approved or posted")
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


@pytest.mark.no_ledger_journey(reason="Row locking only")
async def test_seam3_reconciliation_match_lock_does_not_block_atomic_txn_key_share(
    db: AsyncSession, db_engine, test_user
) -> None:
    txn = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date(2026, 1, 5),
        amount=Decimal("25.00"),
        direction="OUT",
        description="Lock order test",
        currency="SGD",
        dedup_hash=f"seam3-lock-{uuid4()}",
        source_documents=[],
    )
    db.add(txn)
    await db.flush()
    match = ReconciliationMatch(
        atomic_txn_id=txn.id,
        journal_entry_ids=[],
        match_score=90,
        status=ReconciliationStatus.PENDING_REVIEW,
    )
    db.add(match)
    await db.commit()

    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with maker() as session1:
        locked_match = await _get_locked_pending_match(session1, match.id, test_user.id)
        assert locked_match.id == match.id

        async with maker() as session2:
            await session2.execute(text("SET LOCAL lock_timeout = '500ms'"))
            locked_txn_id = await asyncio.wait_for(
                session2.scalar(
                    select(AtomicTransaction.id).where(AtomicTransaction.id == txn.id).with_for_update(key_share=True)
                ),
                timeout=2.0,
            )
            assert locked_txn_id == txn.id
            await session2.rollback()
        await session1.rollback()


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

    orig_execute = AsyncSession.execute

    async def fail_classification_sql(self, statement, *args, **kwargs):
        if "transaction_classification" in str(statement):
            raise OperationalError("SELECT * FROM secret_internal_table", {}, Exception("connection dropped"))
        return await orig_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", fail_classification_sql)
    is_resp = await client.get(
        "/reports/income-statement",
        params={"start_date": "2026-02-01", "end_date": "2026-02-28", "currency": "SGD"},
    )
    assert is_resp.status_code == 503, is_resp.text
    assert "secret_internal_table" not in is_resp.text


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
