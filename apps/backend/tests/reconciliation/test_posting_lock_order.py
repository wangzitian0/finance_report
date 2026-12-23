"""Two-session concurrency tests verifying global posting lock order (#3055)."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.audit import STATEMENT_SOURCE_TYPES
from src.composition import compose_reviewed_disposition_dependencies
from src.extraction import BankStatementStatus, EconomicIntent
from src.ledger import (
    AccountType,
    JournalEntryStatus,
)
from src.ledger.orm.journal import JournalEntry
from src.reconciliation import (
    ReviewedDispositionCommand,
    ReviewedDispositionError,
    auto_fill_default_statement_dispositions,
    submit_reviewed_disposition,
)
from src.reconciliation.extension.auto_fill import _get_or_create_default_counter_account
from tests.api._statement_router_fixtures import add_txn, build_statement, create_statement_account
from tests.factories import UserFactory

pytestmark = pytest.mark.asyncio


async def test_concurrent_autofill_and_reviewed_disposition_share_counter_account_without_deadlock(
    db_engine,
) -> None:
    """Concurrent batch auto-fill and single-row route posting on one shared counter account never deadlock."""
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as setup:
        user = await UserFactory.create_async(setup, email=f"lock3055-{uuid4()}@example.invalid")
        statement_account = await create_statement_account(setup, user.id, "Lock Order Bank")
        statement = build_statement(user.id, f"lock-{uuid4().hex}", 90)
        statement.status = BankStatementStatus.PARSED
        statement.account_id = statement_account.id
        setup.add(statement)
        await setup.flush()
        t1 = await add_txn(
            setup, statement, txn_date=date(2025, 1, 10), description="Coffee", amount=Decimal("12.00"), direction="OUT"
        )
        t2 = await add_txn(
            setup, statement, txn_date=date(2025, 1, 11), description="Lunch", amount=Decimal("18.00"), direction="OUT"
        )
        counter = await _get_or_create_default_counter_account(setup, user.id, AccountType.EXPENSE, "SGD", nature=None)
        await setup.commit()
        user_id, statement_id, t1_id, t2_id, counter_id = user.id, statement.id, t1.id, t2.id, counter.id

    async def run_autofill() -> int:
        async with sessions() as session:
            stmt = await session.get(type(statement), statement_id)
            assert stmt is not None
            count = await auto_fill_default_statement_dispositions(session, stmt, user_id)
            await session.commit()
            return count

    async def run_single_post() -> str:
        async with sessions() as session:
            try:
                await submit_reviewed_disposition(
                    session,
                    transaction_id=t2_id,
                    user_id=user_id,
                    command=ReviewedDispositionCommand(
                        intent=EconomicIntent.EXPENSE,
                        counter_account_id=counter_id,
                        category="General Expense",
                        rationale="Concurrent route disposition",
                    ),
                    dependencies=compose_reviewed_disposition_dependencies(session),
                    base_currency="SGD",
                )
                await session.commit()
                return "posted"
            except ReviewedDispositionError:
                await session.rollback()
                return "already_posted"

    autofill_count, route_outcome = await asyncio.wait_for(
        asyncio.gather(run_autofill(), run_single_post()),
        timeout=15.0,
    )
    assert route_outcome in {"posted", "already_posted"}
    assert autofill_count >= 1

    async with sessions() as verify:
        for txn_id in (t1_id, t2_id):
            posted_count = (
                await verify.execute(
                    select(func.count())
                    .select_from(JournalEntry)
                    .where(
                        JournalEntry.user_id == user_id,
                        JournalEntry.source_id == txn_id,
                        JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES),
                        JournalEntry.status != JournalEntryStatus.VOID,
                    )
                )
            ).scalar_one()
            assert posted_count == 1
