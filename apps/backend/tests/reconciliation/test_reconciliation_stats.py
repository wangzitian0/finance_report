from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from src.extraction import BankStatementStatus, TransactionDirection
from src.extraction.extension.statement_posting import try_auto_approve_high_confidence_statement
from src.ledger import AccountType
from src.reconciliation import (
    ReconciliationStatus,
    execute_matching,
    get_reconciliation_stats,
    list_unmatched_transactions,
)
from src.reconciliation.orm.reconciliation import ReconciliationMatch
from src.reconciliation.data import RECONCILIATION_AUTO_ACCEPT_SCORE, RECONCILIATION_REVIEW_SCORE
from src.reconciliation.extension.repository import SqlReconciliationRepository
from src.reporting.extension.data_quality_service import compute_personal_data_quality
from src.request_context import RequestContext
from src.routers.reconciliation import list_unmatched
from tests.api._statement_router_fixtures import (
    add_reviewed_disposition_rule,
    add_txn,
    build_statement,
    create_statement_account,
)
from tests.factories import (
    AccountFactory,
    AtomicTransactionFactory,
    ReconciliationMatchFactory,
    UserFactory,
    seed_parsed_statement,
)
from tests.statement_ingestion import posting_dependencies


async def test_reconciliation_2465_and_2826_posted_and_stage2_scope(db, test_user) -> None:
    uid = test_user.id
    bank = await create_statement_account(db, uid, "DBS Stats Posted")
    stmt = build_statement(uid, "hash_stats_posted_2465", 90)
    stmt.status, stmt.account_id, stmt.closing_balance = BankStatementStatus.APPROVED, bank.id, Decimal("120.00")
    db.add(stmt)
    await db.flush()
    txn = await add_txn(
        db, stmt, txn_date=date(2025, 1, 8), description="Salary", amount=Decimal("20.00"), direction="IN"
    )
    db.add(txn)
    await db.flush()
    await add_reviewed_disposition_rule(
        db, user_id=uid, keyword="salary", account_type=AccountType.INCOME, category="SALARY"
    )
    await db.commit()

    before = await get_reconciliation_stats(db, uid)
    assert (before.total_transactions, before.matched_transactions, before.unmatched_transactions) == (1, 0, 1)
    assert await try_auto_approve_high_confidence_statement(db, stmt.id, uid, dependencies=posting_dependencies()) == 1
    after = await get_reconciliation_stats(db, uid)
    assert (
        after.total_transactions,
        after.matched_transactions,
        after.unmatched_transactions,
        after.match_rate,
        after.auto_accepted,
    ) == (1, 1, 0, 100.0, 0)
    assert await list_unmatched_transactions(db, uid) == []
    repo = SqlReconciliationRepository(db)
    assert {
        c.source_id
        for c in await repo.list_journal_candidates(user_id=uid, start_date=txn.txn_date, end_date=txn.txn_date)
    } == {txn.id}
    assert txn.id not in {r.id for r in await repo.list_pending_transactions(uid)}
    assert await execute_matching(db, user_id=uid, currency="SGD") == []
    assert (
        await db.scalar(select(func.count(ReconciliationMatch.id)).where(ReconciliationMatch.atomic_txn_id == txn.id))
        == 0
    )

    parsed = await seed_parsed_statement(
        db,
        uid,
        original_filename="parsed_2826.csv",
        transactions=[
            {
                "description": "Pending Stage-1",
                "amount": Decimal("42.00"),
                "direction": TransactionDirection.OUT,
                "date": date(2026, 3, 10),
            }
        ],
    )
    approved = await seed_parsed_statement(
        db,
        uid,
        original_filename="approved_2826.csv",
        transactions=[
            {
                "description": "Approved Stage-2",
                "amount": Decimal("88.00"),
                "direction": TransactionDirection.OUT,
                "date": date(2026, 2, 10),
            }
        ],
    )
    approved.statement.account_id, approved.statement.status = bank.id, BankStatementStatus.APPROVED
    await db.commit()
    parsed_txn, approved_txn = parsed.transactions[0], approved.transactions[0]
    s2 = await get_reconciliation_stats(db, uid)
    assert (s2.total_transactions, s2.unmatched_transactions) == (2, 1)
    unscoped = await list_unmatched(statement_id=None, limit=100, offset=0, ctx=RequestContext(db, uid))
    scoped = await list_unmatched(statement_id=parsed.statement.id, limit=100, offset=0, ctx=RequestContext(db, uid))
    assert [i.id for i in unscoped.items] == [approved_txn.id] and unscoped.total == 1
    assert [i.id for i in scoped.items] == [parsed_txn.id] and scoped.total == 1
    assert {i.id for i in await repo.list_pending_transactions(uid)} == {parsed_txn.id, approved_txn.id}
    assert (
        await compute_personal_data_quality(db, uid, as_of_date=date(2026, 3, 31), currency="SGD")
    ).reconciliation_purity_invariant.delta == Decimal(1)
