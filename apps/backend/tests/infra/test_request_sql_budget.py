"""SQL statement and write-freedom budgets for sampled request endpoints."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import src.request_context as request_context_mod
from src.extraction import BankStatementStatus, DocumentType, list_statement_contributions
from src.extraction.base.result import (
    ExtractedPositionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
)
from src.extraction.extension.statement_results import persist_statement_extraction_result
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.pricing import list_manual_valuation_contributions, record_manual_valuation
from src.request_context import RequestContext
from tests.factories import AccountFactory, JournalEntryFactory, UserFactory
from tests.query_budget import capture_sql

pytestmark = pytest.mark.asyncio
_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


async def _get_readonly_budget(client: AsyncClient, db_engine, path: str, budget: int) -> dict:
    with capture_sql(db_engine, normalize=True) as stmts:
        resp = await client.get(path)
    assert resp.status_code == 200, resp.text
    assert [s for s in stmts if s.split(" ", 1)[0].upper() in _WRITE_PREFIXES] == [], stmts
    assert len(stmts) <= budget, (path, len(stmts), stmts)
    return resp.json()


async def test_readonly_endpoint_sql_budgets(client: AsyncClient, db: AsyncSession, db_engine, test_user: User) -> None:
    await JournalEntryFactory.create_balanced_async(db, test_user.id, entry_date=date(2026, 1, 15), memo="Salary")
    await db.commit()
    for path, budget in (
        ("/accounts", 8),
        ("/reports/balance-sheet", 25),
        # Every page reads the list of open points.
        ("/book/open", 90),
    ):
        await _get_readonly_budget(client, db_engine, path, budget)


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
    account = await AccountFactory.create_async(db, user_id=user_id)
    statement = StatementSummary(
        user_id=user_id,
        account_id=account.id,
        uploaded_document_id=doc.id,
        file_hash=source_digest,
        institution=result.institution,
        account_last4=result.account_last4,
        currency=result.statement_currency,
        period_start=result.period_start,
        period_end=result.period_end,
        opening_balance=None,
        closing_balance=None,
        status=BankStatementStatus.APPROVED,
    )
    db.add(statement)
    await db.flush()
    await persist_statement_extraction_result(db, statement=statement, result=result)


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
            val_contribs = await list_manual_valuation_contributions(db, user_id=user.id, as_of=date(2026, 12, 31))
        assert len(stmt_contribs) == count and len(val_contribs) == count
        return len(stmt_sql), len(val_sql), len(stmt_contribs), len(val_contribs)

    stmt_1, val_1, _, _ = await _seed_and_measure(1)
    stmt_5, val_5, _, _ = await _seed_and_measure(5)
    assert stmt_5 - stmt_1 <= 1, (stmt_1, stmt_5)
    assert val_5 - val_1 <= 1, (val_1, val_5)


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
