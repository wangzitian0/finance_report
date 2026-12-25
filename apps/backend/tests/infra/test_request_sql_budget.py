"""SQL statement and write-freedom budgets for sampled request endpoints."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import src.request_context as request_context_mod
from src.audit import SqlTraceRecordRepository, TraceEmitter
from src.extraction import BankStatementStatus, DocumentType, TransactionDirection, list_statement_contributions
from src.extraction.base.result import (
    ExtractedPositionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.extension.extraction_trace import build_extraction_trace_records, extraction_trace_policy_registry
from src.extraction.extension.reviewed_statement_envelope import persist_statement_extraction_result
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.pricing import ResolutionPolicy, record_manual_valuation, resolve_manual_valuation_contributions
from src.reconciliation import ReconciliationStatus
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from src.request_context import RequestContext
from src.workflow import (
    clear_readiness_cache,
    get_workflow_status,
    read_or_compute_package_readiness,
    stored_package_readiness,
)
from src.workflow.extension.events import ensure_workflow_events_synced
from tests._support.reconciliation_fixtures import _seed_approved_statement_with_posted_txn
from tests._support.statement_fixtures import attach_reviewed_corpus_semantics
from tests.factories import JournalEntryFactory, UserFactory, seed_parsed_statement
from tests.query_budget import capture_sql

pytestmark = pytest.mark.asyncio
_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")
APPROVE_SMALL_ROWS = 8
APPROVE_LARGE_ROWS = 80
MAX_EXTRA_STATEMENTS_PER_MATCH = 3


async def _get_readonly_budget(client: AsyncClient, db_engine, path: str, budget: int) -> dict:
    with capture_sql(db_engine, normalize=True) as stmts:
        resp = await client.get(path)
    assert resp.status_code == 200, resp.text
    assert [s for s in stmts if s.split(" ", 1)[0].upper() in _WRITE_PREFIXES] == [], stmts
    assert len(stmts) <= budget, (path, len(stmts), stmts)
    return resp.json()


async def test_readonly_endpoint_sql_budgets(client: AsyncClient, db: AsyncSession, db_engine, test_user: User) -> None:
    clear_readiness_cache()
    await JournalEntryFactory.create_balanced_async(db, test_user.id, entry_date=date(2026, 1, 15), memo="Salary")
    await db.commit()
    for path, budget in (
        ("/accounts", 8),
        ("/reconciliation/transfers/summary", 15),
        ("/reports/balance-sheet", 25),
    ):
        await _get_readonly_budget(client, db_engine, path, budget)
    cold_status = await _get_readonly_budget(client, db_engine, "/workflow/status", 90)
    # Repeat read-only poll without WorkflowSyncState write must hit the stamp-verified readiness cache (#3347).
    cached_status = await _get_readonly_budget(client, db_engine, "/workflow/status", 12)
    assert cached_status["report_readiness"] == cold_status["report_readiness"]
    assert cached_status["event_counts"] == cold_status["event_counts"]
    assert cached_status["primary_state"] == cold_status["primary_state"]
    assert cached_status["next_action"] == cold_status["next_action"]
    # Mutation changes workflow_input_stamp and immediately bypasses stale cached readiness (#3347).
    await seed_parsed_statement(
        db,
        test_user.id,
        institution="DBS",
        original_filename="invalidate_cache.pdf",
        opening_balance=Decimal("100.00"),
        transactions=_statement_rows(2, date(2026, 2, 1)),
    )
    await db.commit()
    refreshed_status = await _get_readonly_budget(client, db_engine, "/workflow/status", 90)
    assert refreshed_status["event_counts"]["action_required"] > cached_status["event_counts"]["action_required"]

    await ensure_workflow_events_synced(db, user_id=test_user.id, base_currency="SGD")
    await db.commit()
    await _get_readonly_budget(client, db_engine, "/workflow/status", 12)


async def _seed_authoritative_statement_result(db: AsyncSession, user_id: UUID, idx: int) -> None:
    source_digest = f"{idx:064x}"
    result = StatementExtractionResult.create(
        producer_version="brokerage-parser@1",
        source_content_digest=source_digest,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
        institution="Example Broker",
        account_last4="1234",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        balances=(),
        transactions=(),
        positions=(
            ExtractedPositionFact(
                fact_id=f"position-{idx}",
                symbol="AAPL",
                quantity=Decimal("10") + idx,
                market_value=Decimal("1855.00") + idx,
                currency="USD",
                confidence=Decimal("0.93"),
            ),
        ),
        confidence=Decimal("0.93"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="csv",
            method=ExtractionMethod.DETERMINISTIC,
            provider="brokerage-parser",
            model="brokerage-parser@1",
        ),
        statement_currency="USD",
    )
    doc = UploadedDocument(
        user_id=user_id,
        file_path=f"memory://sql-budget/{source_digest}",
        file_hash=source_digest,
        original_filename=f"brokerage_{idx}.csv",
        document_type=DocumentType.BROKERAGE_STATEMENT,
    )
    db.add(doc)
    await db.flush()
    statement = StatementSummary(
        user_id=user_id,
        uploaded_document_id=doc.id,
        file_hash=source_digest,
        institution=result.institution,
        account_last4=result.account_last4,
        currency=result.statement_currency,
        period_start=result.period_start,
        period_end=result.period_end,
        opening_balance=None,
        closing_balance=None,
        status=BankStatementStatus.PARSED,
    )
    db.add(statement)
    await db.flush()
    traces = build_extraction_trace_records(
        result,
        user_id=user_id,
        execution_id=f"test:{statement.id}:result:{result.result_id}",
        occurred_at=datetime.now(UTC),
    )
    emitter = TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry()))
    await emitter.emit_many(traces)
    await persist_statement_extraction_result(
        db, statement=statement, result=result, source_trace_record_id=traces[0].record_id
    )


async def test_contribution_reads_scale_o1_with_statement_and_valuation_count(db: AsyncSession, db_engine) -> None:
    async def _seed_and_measure(count: int) -> tuple[int, int, int, int]:
        user = await UserFactory.create_async(db)
        for idx in range(count):
            await _seed_authoritative_statement_result(db, user.id, idx)
            await record_manual_valuation(
                db,
                user.id,
                component_type="property_value",
                liquidity_class="illiquid",
                as_of=date(2026, 6, 1),
                value=Decimal("500000.00") + idx,
                currency="SGD",
                source=f"appraisal-{idx}",
            )
        await db.commit()
        with capture_sql(db_engine, normalize=True) as stmt_sql:
            stmt_contribs = await list_statement_contributions(db, user_id=user.id, as_of=date(2026, 12, 31))
        with capture_sql(db_engine, normalize=True) as val_sql:
            val_contribs = await resolve_manual_valuation_contributions(
                db, user_id=user.id, as_of=date(2026, 12, 31), policy=ResolutionPolicy(max_age_days=365)
            )
        assert len(stmt_contribs) == count and all(c.is_authoritative for c in stmt_contribs)
        assert len(val_contribs) == count and all(v.is_authoritative for v in val_contribs)
        return len(stmt_sql), len(val_sql), len(stmt_contribs), len(val_contribs)

    stmt_1, val_1, _, _ = await _seed_and_measure(1)
    stmt_5, val_5, _, _ = await _seed_and_measure(5)
    assert stmt_5 - stmt_1 <= 1, (stmt_1, stmt_5)
    assert val_5 - val_1 <= 1, (val_1, val_5)


async def test_readiness_cache_isolates_uncommitted_writes_and_currencies(db: AsyncSession, test_user: User) -> None:
    clear_readiness_cache()
    user_id = test_user.id
    await ensure_workflow_events_synced(db, user_id=user_id, base_currency="SGD")
    await db.rollback()
    # Uncommitted ensure_workflow_events_synced rollback must NOT leak db_synced=True or poison cache.
    assert await stored_package_readiness(db, user_id=user_id, base_currency="SGD") is None

    # Dirty/uncommitted ORM write in session must bypass cache reads and writes.
    await JournalEntryFactory.create_balanced_async(db, user_id, entry_date=date(2026, 3, 1), memo="Uncommitted")
    status_dirty = await get_workflow_status(db, user_id=user_id, base_currency="SGD")
    assert status_dirty.report_readiness.state.value == "blocked"
    await db.rollback()
    assert await stored_package_readiness(db, user_id=user_id, base_currency="SGD") is None

    # Syncing SGD must not satisfy a different currency (USD) lookup via WorkflowSyncState.
    await ensure_workflow_events_synced(db, user_id=user_id, base_currency="SGD")
    await db.commit()
    assert await stored_package_readiness(db, user_id=user_id, base_currency="SGD") is not None
    assert await stored_package_readiness(db, user_id=user_id, base_currency="USD") is None
    usd = await read_or_compute_package_readiness(db, user_id=user_id, base_currency="USD")
    assert usd["state"] in {"draft", "blocked", "ready"}


def _statement_rows(count: int, first_day: date) -> list[dict]:
    return [
        {
            "description": f"{'Salary' if i % 7 == 0 else 'Merchant'} {i}",
            "amount": Decimal("1000.00") + i if i % 7 == 0 else Decimal("12.34") + i,
            "direction": TransactionDirection.IN if i % 7 == 0 else TransactionDirection.OUT,
            "date": first_day + timedelta(days=i),
        }
        for i in range(count)
    ]


async def _seed_reviewed_statement(db: AsyncSession, user_id: UUID, *, count: int, first_day: date) -> str:
    seeded = await seed_parsed_statement(
        db,
        user_id,
        institution="DBS",
        original_filename=f"approve_budget_{first_day.isoformat()}.pdf",
        opening_balance=Decimal("1000.00"),
        transactions=_statement_rows(count, first_day),
    )
    seeded.statement.period_start, seeded.statement.period_end = first_day, first_day + timedelta(days=count - 1)
    await attach_reviewed_corpus_semantics(db, user_id, seeded.transactions)
    await db.commit()
    return str(seeded.id)


async def _approve_and_count(client: AsyncClient, db_engine, statement_id: str) -> tuple[dict, list[str]]:
    review = await client.get(f"/statements/{statement_id}/review")
    assert review.status_code == 200, review.text
    with capture_sql(db_engine, normalize=True) as statements:
        response = await client.post(f"/statements/{statement_id}/approvals", json={"create_account_if_missing": True})
    assert response.status_code == 200 and len(statements) > 30, (response.text, len(statements))
    return response.json(), statements


@pytest.mark.old_path
async def test_extraction_statement_approve_2_3_sql_budget_and_scaling(
    client: AsyncClient, db: AsyncSession, db_engine, test_user: User
) -> None:
    small_id = await _seed_reviewed_statement(db, test_user.id, count=APPROVE_SMALL_ROWS, first_day=date(2026, 1, 1))
    small_body, small_sql = await _approve_and_count(client, db_engine, small_id)
    large_id = await _seed_reviewed_statement(db, test_user.id, count=APPROVE_LARGE_ROWS, first_day=date(2026, 3, 1))
    large_body, large_sql = await _approve_and_count(client, db_engine, large_id)
    per_entry = sum(c for c in Counter(large_sql).values() if c >= APPROVE_LARGE_ROWS)
    slope = (len(large_sql) - len(small_sql)) / (APPROVE_LARGE_ROWS - APPROVE_SMALL_ROWS)
    assert (small_body["journal_entries_created"], large_body["journal_entries_created"]) == (
        APPROVE_SMALL_ROWS,
        APPROVE_LARGE_ROWS,
    )
    # 98 + 1 for same-month other-account check (#2917) + 1 for suggestions that wait for a decision + 1 to look
    # the rows up among hand-recorded entries before they are posted + 4 to settle the transfers of the whole book: its
    # lock, the approved periods, the settlements booked so far, and the open rows + 1 to look for statements of one
    # account that list the same days + 1 to look for rows that a person had named before the statement was removed.
    assert len(small_sql) <= 107, len(small_sql)
    assert len(large_sql) <= 105 and per_entry == 0 and slope <= 0.5


async def _approve_batch_and_count(
    client: AsyncClient, db: AsyncSession, db_engine, user_id: UUID, count: int, tag: str
) -> tuple[dict, int]:
    match_ids = []
    for index in range(count):
        _, _, txn, _ = await _seed_approved_statement_with_posted_txn(db, user_id, f"{tag}-{index}")
        match = ReconciliationMatch(
            atomic_txn_id=txn.id, match_score=75, status=ReconciliationStatus.PENDING_REVIEW, version=1
        )
        db.add(match)
        await db.flush()
        match_ids.append(str(match.id))
    await db.commit()
    with capture_sql(db_engine, normalize=True) as batch_stmts:
        response = await client.post("/reconciliation/matches", json={"action": "accept", "match_ids": match_ids})
    assert response.status_code == 200, response.text
    return response.json(), len(batch_stmts)


async def test_batch_approve_over_http_costs_a_bounded_number_of_statements_per_match(
    client: AsyncClient, db: AsyncSession, db_engine, test_user: User
) -> None:
    small_body, sql_1 = await _approve_batch_and_count(client, db, db_engine, test_user.id, 1, "BudgetBatch1")
    large_body, sql_5 = await _approve_batch_and_count(client, db, db_engine, test_user.id, 5, "BudgetBatch5")
    assert small_body["approved_count"] == 1
    assert large_body["approved_count"] == 5
    assert set(large_body) == {"approved_count", "rejected_count", "journal_entries_reconciled"}
    slope = (sql_5 - sql_1) / 4
    assert sql_5 - sql_1 <= 10 and slope <= MAX_EXTRA_STATEMENTS_PER_MATCH, (
        f"{sql_1} -> {sql_5} statements, slope {slope:.1f}"
    )


@pytest.mark.no_db
async def test_request_context_memoizes_base_currency(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_base_currency(_db, *, user_id) -> str:
        nonlocal calls
        calls += 1
        return "USD"

    monkeypatch.setattr(request_context_mod, "get_effective_base_currency", fake_base_currency)
    ctx = RequestContext(db=AsyncMock(), user_id=uuid4())
    assert await ctx.get_base_currency() == "USD" and await ctx.get_base_currency() == "USD" and calls == 1
