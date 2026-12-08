"""SQL statement and write-freedom budgets for sampled request endpoints."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import src.request_context as request_context_mod
from src.extraction import TransactionDirection
from src.identity.extension.sql import User
from src.reconciliation import ReconciliationStatus
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from src.request_context import RequestContext
from src.workflow.extension.events import ensure_workflow_events_synced
from tests._support.reconciliation_fixtures import _seed_approved_statement_with_posted_txn
from tests._support.statement_fixtures import attach_reviewed_corpus_semantics
from tests.factories import JournalEntryFactory, seed_parsed_statement
from tests.query_budget import capture_sql

pytestmark = pytest.mark.asyncio
_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")
APPROVE_SMALL_ROWS = 8
APPROVE_LARGE_ROWS = 80
MAX_EXTRA_STATEMENTS_PER_MATCH = 3


async def _get_readonly_budget(client: AsyncClient, db_engine, path: str, budget: int | None = None) -> None:
    with capture_sql(db_engine, normalize=True) as stmts:
        resp = await client.get(path)
    assert resp.status_code == 200, resp.text
    assert [s for s in stmts if s.split(" ", 1)[0].upper() in _WRITE_PREFIXES] == [], stmts
    if budget is not None:
        assert len(stmts) <= budget, stmts


async def test_readonly_endpoint_sql_budgets(client: AsyncClient, db: AsyncSession, db_engine, test_user: User) -> None:
    await JournalEntryFactory.create_balanced_async(db, test_user.id, entry_date=date(2026, 1, 15), memo="Salary")
    await db.commit()
    for path, budget in (
        ("/accounts", 8),
        ("/reconciliation/transfers/summary", None),
        ("/reports/balance-sheet", 25),
        ("/workflow/status", None),
    ):
        await _get_readonly_budget(client, db_engine, path, budget)
    await ensure_workflow_events_synced(db, user_id=test_user.id, base_currency="SGD")
    await db.commit()
    await _get_readonly_budget(client, db_engine, "/workflow/status", 40)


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


async def test_AC_extraction_statement_approve_2_3_sql_budget_and_scaling(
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
    # 98 + 1 for same-month other-account check (#2917).
    assert len(small_sql) <= 99, len(small_sql)
    assert len(large_sql) <= 100 and per_entry == 0 and slope <= 0.5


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
