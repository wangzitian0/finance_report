"""Tests for the 6 read-only PydanticAI advisor tools and agent tool-calling wiring."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from infra2_sdk.llm import DecodingSpec
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor import AIAdvisorService, AdvisorToolDeps, build_advisor_tools
from src.advisor.extension.tools import (
    get_balance_sheet,
    get_cash_flow,
    get_income_statement,
    get_portfolio_holdings,
    get_reconciliation_status,
    get_statements_overview,
)
from src.extraction import BankStatementStatus
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.llm.extension.agent import CallSite, iterate_text
from tests.factories import UserFactory


@pytest.mark.uc("UC-50")
async def test_advisor_tools_enforce_user_scope_redaction_and_read_all_six_tools(db: AsyncSession, test_user) -> None:
    other_user = UserFactory.build()
    db.add(other_user)
    await db.flush()

    cash = Account(user_id=test_user.id, name="DBS 4111222233334444", type=AccountType.ASSET, currency="SGD")
    salary = Account(user_id=test_user.id, name="Salary", type=AccountType.INCOME, currency="SGD")
    foreign_cash = Account(user_id=other_user.id, name="Foreign Cash", type=AccountType.ASSET, currency="SGD")
    foreign_salary = Account(user_id=other_user.id, name="Foreign Salary", type=AccountType.INCOME, currency="SGD")
    db.add_all([cash, salary, foreign_cash, foreign_salary])
    await db.flush()

    own_entry = JournalEntry(
        user_id=test_user.id,
        entry_date=date(2025, 3, 15),
        memo="March Payroll",
        status=JournalEntryStatus.POSTED,
    )
    foreign_entry = JournalEntry(
        user_id=other_user.id,
        entry_date=date(2025, 3, 15),
        memo="Foreign Payroll",
        status=JournalEntryStatus.POSTED,
    )
    db.add_all([own_entry, foreign_entry])
    await db.flush()

    db.add_all(
        [
            JournalLine(
                journal_entry_id=own_entry.id,
                account_id=cash.id,
                direction=Direction.DEBIT,
                amount=Decimal("2500.00"),
                currency="SGD",
            ),
            JournalLine(
                journal_entry_id=own_entry.id,
                account_id=salary.id,
                direction=Direction.CREDIT,
                amount=Decimal("2500.00"),
                currency="SGD",
            ),
            JournalLine(
                journal_entry_id=foreign_entry.id,
                account_id=foreign_cash.id,
                direction=Direction.DEBIT,
                amount=Decimal("99999.00"),
                currency="SGD",
            ),
            JournalLine(
                journal_entry_id=foreign_entry.id,
                account_id=foreign_salary.id,
                direction=Direction.CREDIT,
                amount=Decimal("99999.00"),
                currency="SGD",
            ),
            StatementSummary(
                user_id=test_user.id,
                file_hash="own-hash-1",
                institution="DBS 4111222233334444",
                currency="SGD",
                status=BankStatementStatus.PARSED,
                period_start=date(2025, 3, 1),
                period_end=date(2025, 3, 31),
                created_at=datetime(2025, 3, 31, tzinfo=UTC),
            ),
            StatementSummary(
                user_id=other_user.id,
                file_hash="other-hash-1",
                institution="SECRET FOREIGN BANK",
                currency="SGD",
                status=BankStatementStatus.PARSED,
                period_start=date(2025, 3, 1),
                period_end=date(2025, 3, 31),
                created_at=datetime(2025, 3, 31, tzinfo=UTC),
            ),
        ]
    )
    await db.commit()

    deps = AdvisorToolDeps(user_id=test_user.id, base_currency="SGD", db=db)
    ctx = SimpleNamespace(deps=deps)

    bs = json.loads(await get_balance_sheet(ctx, as_of_date="2025-03-31", currency="SGD"))  # type: ignore[arg-type]
    assert Decimal(str(bs["total_assets"])) == Decimal("2500.00")
    assert "4111222233334444" not in json.dumps(bs)

    inc = json.loads(await get_income_statement(ctx, start_date="2025-03-01", end_date="2025-03-31"))  # type: ignore[arg-type]
    assert Decimal(str(inc["total_income"])) == Decimal("2500.00")

    empty_inc = json.loads(await get_income_statement(ctx, start_date="2019-03-01", end_date="2019-03-31"))  # type: ignore[arg-type]
    assert empty_inc["has_records"] is False
    assert "total_expenses" not in empty_inc and "total_income" not in empty_inc

    cf = json.loads(await get_cash_flow(ctx, start_date="2025-03-01", end_date="2025-03-31"))  # type: ignore[arg-type]
    assert "summary" in cf

    portfolio = json.loads(await get_portfolio_holdings(ctx))  # type: ignore[arg-type]
    assert portfolio == {"holdings": []}

    stmts = json.loads(await get_statements_overview(ctx))  # type: ignore[arg-type]
    assert len(stmts["statements"]) == 1
    assert "SECRET FOREIGN BANK" not in json.dumps(stmts)
    assert "4111222233334444" not in json.dumps(stmts)

    rec = json.loads(await get_reconciliation_status(ctx))  # type: ignore[arg-type]
    assert "total_transactions" in rec


async def test_iterate_text_executes_advisor_tools_with_test_model(db: AsyncSession, test_user, monkeypatch) -> None:
    cash = Account(user_id=test_user.id, name="Main Bank", type=AccountType.ASSET, currency="SGD")
    salary = Account(user_id=test_user.id, name="Salary", type=AccountType.INCOME, currency="SGD")
    db.add_all([cash, salary])
    await db.flush()
    entry = JournalEntry(
        user_id=test_user.id,
        entry_date=date(2025, 3, 10),
        memo="Salary",
        status=JournalEntryStatus.POSTED,
    )
    db.add(entry)
    await db.flush()
    db.add_all(
        [
            JournalLine(
                journal_entry_id=entry.id,
                account_id=cash.id,
                direction=Direction.DEBIT,
                amount=Decimal("1000.00"),
                currency="SGD",
            ),
            JournalLine(
                journal_entry_id=entry.id,
                account_id=salary.id,
                direction=Direction.CREDIT,
                amount=Decimal("1000.00"),
                currency="SGD",
            ),
        ]
    )
    await db.commit()

    deps = AdvisorToolDeps(user_id=test_user.id, base_currency="SGD", db=db)
    tools = build_advisor_tools()
    assert len(tools) == 6

    from pydantic_ai import Agent

    original_create = Agent

    def _patched_create(*_args, **kwargs):
        return original_create(
            TestModel(call_tools=["get_balance_sheet"]),
            deps_type=kwargs.get("deps_type", object),
            tools=kwargs.get("tools", ()),
            instructions=kwargs.get("instructions"),
        )

    monkeypatch.setattr("src.config.settings.ai_api_key", "test-key")
    with patch("src.llm.extension.agent.create_llm_agent", side_effect=_patched_create):
        chunks = [
            chunk
            async for chunk in iterate_text(
                CallSite.ADVISOR_CHAT,
                "large",
                "Check my 2025-03 balance sheet",
                decoding=DecodingSpec(decoding_version="test.v1", thinking="off"),
                deps_type=AdvisorToolDeps,
                deps=deps,
                tools=tools,
            )
        ]
    output = "".join(chunks)
    assert "get_balance_sheet" in output


@pytest.mark.no_db
def test_grounding_metadata_no_longer_requires_english_token_allowlist() -> None:
    service = AIAdvisorService()
    meta = service.build_chat_grounding_metadata({"total_assets": "SGD 1000.00"}, "看看我三月的账单情况")
    assert any(c.source_ref == "financial_summary" for c in meta.citations)
