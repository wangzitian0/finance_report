"""Batch invariants and O(1) SQL query count tests for `auto_fill_default_statement_dispositions`."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import STATEMENT_SOURCE_TYPES
from src.audit.orm.trace_record import TraceRecordRow
from src.composition import compose_reviewed_disposition_dependencies
from src.extraction import (
    BankStatementStatus,
    DispositionContext,
    DispositionMode,
    EconomicIntent,
    IntentProposal,
    IntentProposalOrigin,
    StatementTransaction,
    emit_disposition_trace_records,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType, JournalEntryStatus
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.reconciliation import ClassificationStatus, ReviewedDispositionError, RuleType
from src.reconciliation.extension.auto_fill import auto_fill_default_statement_dispositions
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from tests.api._statement_router_fixtures import add_statement, add_txn, create_statement_account
from tests.factories import UserFactory

pytestmark = pytest.mark.asyncio


async def test_auto_fill_o1_sql_query_count_and_applied_superseded_drafts(db_engine) -> None:
    """Invariant 5 + O(1) SQL: 5 vs 25 txns executes constant SQL queries and merges draft tags."""
    sessions = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def _seed_and_run(
        txn_count: int,
    ) -> tuple[int, list[tuple[TransactionClassification, TransactionClassification]]]:
        async with sessions() as session:
            user = await UserFactory.create_async(session, email=f"autofill-o1-{txn_count}-{uuid4()}@example.invalid")
            bank = await create_statement_account(session, user.id, f"Bank O1 {txn_count}")
            stmt = await add_statement(session, user.id, f"hash-o1-{txn_count}-{uuid4().hex}", account_id=bank.id)
            stmt.status = BankStatementStatus.PARSED
            exp_acc = Account(
                user_id=user.id, name="Travel Expenses", type=AccountType.EXPENSE, currency="SGD", is_active=True
            )
            other_acc = Account(
                user_id=user.id, name="Other Expenses", type=AccountType.EXPENSE, currency="SGD", is_active=True
            )
            session.add_all([exp_acc, other_acc])
            await session.flush()

            rule1 = ClassificationRule(
                user_id=user.id,
                version_number=1,
                effective_date=date(2025, 1, 1),
                is_active=True,
                rule_name="draft-rule-1",
                rule_type=RuleType.KEYWORD_MATCH,
                rule_config={},
                created_by=user.id,
            )
            rule2 = ClassificationRule(
                user_id=user.id,
                version_number=2,
                effective_date=date(2025, 1, 1),
                is_active=True,
                rule_name="draft-rule-2",
                rule_type=RuleType.ML_MODEL,
                rule_config={},
                created_by=user.id,
            )
            session.add_all([rule1, rule2])
            await session.flush()

            draft_pairs: list[tuple[object, object]] = []
            for idx in range(txn_count):
                txn = await add_txn(
                    session,
                    stmt,
                    txn_date=date(2025, 1, 1) + timedelta(days=idx),
                    description=f"Merchant {idx}",
                    amount=Decimal("15.00"),
                    direction="OUT",
                )
                winner = TransactionClassification(
                    atomic_txn_id=txn.id,
                    rule_version_id=rule1.id,
                    account_id=exp_acc.id,
                    tags={"category": "Travel", "source_tag": "preserve_me"},
                    confidence_score=91,
                    status=ClassificationStatus.DRAFT,
                    created_at=datetime(2025, 1, 2, tzinfo=UTC),
                )
                loser = TransactionClassification(
                    atomic_txn_id=txn.id,
                    rule_version_id=rule2.id,
                    account_id=other_acc.id,
                    tags={"category": "Misc"},
                    confidence_score=70,
                    status=ClassificationStatus.DRAFT,
                    created_at=datetime(2025, 1, 1, tzinfo=UTC),
                )
                session.add_all([winner, loser])
                draft_pairs.append((winner, loser))
            await session.flush()
            winner_ids = [w.id for w, _ in draft_pairs]
            loser_ids = [loser.id for _, loser in draft_pairs]
            await session.commit()
            user_id, stmt_id = user.id, stmt.id

        async with sessions() as run_session:
            stmt_ref = await run_session.get(StatementSummary, stmt_id)
            assert stmt_ref is not None
            query_count = 0

            def _count_queries(*_args) -> None:
                nonlocal query_count
                query_count += 1

            sync_engine = db_engine.sync_engine
            event.listen(sync_engine, "before_cursor_execute", _count_queries)
            try:
                resolved = await auto_fill_default_statement_dispositions(run_session, stmt_ref, user_id)
                await run_session.commit()
            finally:
                event.remove(sync_engine, "before_cursor_execute", _count_queries)
            assert resolved == txn_count

        async with sessions() as verify:
            winners = {
                c.id: c
                for c in (
                    await verify.execute(
                        select(TransactionClassification).where(TransactionClassification.id.in_(winner_ids))
                    )
                )
                .scalars()
                .all()
            }
            losers = {
                c.id: c
                for c in (
                    await verify.execute(
                        select(TransactionClassification).where(TransactionClassification.id.in_(loser_ids))
                    )
                )
                .scalars()
                .all()
            }
            paired = [(winners[w_id], losers[l_id]) for w_id, l_id in zip(winner_ids, loser_ids, strict=True)]
            return query_count, paired

    q_5, pairs_5 = await _seed_and_run(5)
    q_25, pairs_25 = await _seed_and_run(25)

    assert abs(q_25 - q_5) <= 2, f"Expected O(1) SQL queries across 5 vs 25 txns, got {q_5} vs {q_25}"
    assert q_25 <= 55, f"Expected bounded batch query count, got {q_25}"
    for winner, loser in [*pairs_5, *pairs_25]:
        assert winner.status == ClassificationStatus.APPLIED
        assert winner.tags == {
            "category": "Travel",
            "source_tag": "preserve_me",
            "accepted_by_user": True,
            "filled_by_default": True,
        }
        assert loser.status == ClassificationStatus.SUPERSEDED


async def test_auto_fill_auto_bank_custody_resolution(db: AsyncSession, test_user) -> None:
    """Invariant 3: creates AUTO-BANK custody account once and binds unmapped statement."""
    stmt = await add_statement(
        db,
        test_user.id,
        f"hash-autobank-{uuid4().hex}",
        account_id=None,
        institution="OCBC",
        account_last4="9988",
        currency="SGD",
    )
    t1 = await add_txn(
        db, stmt, txn_date=date(2025, 1, 5), description="Coffee", amount=Decimal("5.00"), direction="OUT"
    )
    t2 = await add_txn(
        db, stmt, txn_date=date(2025, 1, 6), description="Bonus", amount=Decimal("200.00"), direction="IN"
    )

    resolved = await auto_fill_default_statement_dispositions(db, stmt, test_user.id)
    assert resolved == 2
    assert stmt.account_id is not None

    custody = await db.get(Account, stmt.account_id)
    assert custody is not None
    assert custody.code == "AUTO-BANK"
    assert custody.name == "OCBC ••9988"
    assert custody.currency == "SGD"

    posted = (
        await db.execute(
            select(func.count())
            .select_from(JournalEntry)
            .where(
                JournalEntry.user_id == test_user.id,
                JournalEntry.source_id.in_([t1.id, t2.id]),
                JournalEntry.source_type.in_(STATEMENT_SOURCE_TYPES),
                JournalEntry.status != JournalEntryStatus.VOID,
            )
        )
    ).scalar_one()
    assert posted == 2


async def test_auto_fill_manual_decision_conflict_rejects_atomically(db: AsyncSession, test_user) -> None:
    """Invariant 2: conflicting pre-recorded manual decision fails with ReviewedDispositionError."""
    bank = await create_statement_account(db, test_user.id, "Conflict Bank")
    stmt = await add_statement(db, test_user.id, f"hash-conflict-{uuid4().hex}", account_id=bank.id)
    t1 = await add_txn(
        db, stmt, txn_date=date(2025, 1, 10), description="Lunch", amount=Decimal("18.00"), direction="OUT"
    )
    custom_acc = Account(
        user_id=test_user.id, name="Custom Dining", type=AccountType.EXPENSE, currency="SGD", is_active=True
    )
    db.add(custom_acc)
    await db.flush()

    deps = compose_reviewed_disposition_dependencies(db)
    stxn = StatementTransaction(
        transaction_id=t1.id,
        transaction_date=t1.txn_date,
        amount=t1.amount,
        currency=t1.currency,
        direction=t1.direction,
        description=t1.description,
    )
    proposal = IntentProposal(
        schema_version="1",
        policy_version="reviewed-disposition-v1",
        origin=IntentProposalOrigin.MANUAL_ADJUDICATION,
        intent=EconomicIntent.EXPENSE,
        category="Custom Dining",
        confidence=None,
        evidence=("reviewed-command:manual-custom",),
    )
    decision = deps.disposition_policy.decide(
        stxn,
        proposal=proposal,
        context=DispositionContext(counter_account_id=custom_acc.id, counter_account_type=custom_acc.type.value),
        mode=DispositionMode.ENFORCE,
    )
    await emit_disposition_trace_records(
        emitter=deps.trace_emitter,
        user_id=test_user.id,
        execution_id=f"reviewed-disposition:{t1.id}:manual-custom",
        occurred_at=datetime.now(UTC),
        transaction=stxn,
        proposal=proposal,
        decision=decision,
    )
    await db.flush()

    with pytest.raises(ReviewedDispositionError, match="incompatible with the already-recorded decision"):
        await auto_fill_default_statement_dispositions(db, stmt, test_user.id)


async def test_auto_fill_kn_failure_zero_residue_rollback(db: AsyncSession, test_user) -> None:
    """Invariant 4: mid-batch failure rolls back custody binding, traces, entries, and draft states."""
    stmt = await add_statement(
        db,
        test_user.id,
        f"hash-rollback-{uuid4().hex}",
        account_id=None,
        institution="UOB",
        account_last4="5566",
        currency="SGD",
    )
    rule = ClassificationRule(
        user_id=test_user.id,
        version_number=1,
        effective_date=date(2025, 1, 1),
        is_active=True,
        rule_name="rollback-rule",
        rule_type=RuleType.KEYWORD_MATCH,
        rule_config={},
        created_by=test_user.id,
    )
    exp_acc = Account(user_id=test_user.id, name="Utilities", type=AccountType.EXPENSE, currency="SGD", is_active=True)
    db.add_all([rule, exp_acc])
    await db.flush()

    t1 = await add_txn(
        db, stmt, txn_date=date(2025, 1, 7), description="Power", amount=Decimal("40.00"), direction="OUT"
    )
    t2 = await add_txn(
        db, stmt, txn_date=date(2025, 1, 8), description="Water", amount=Decimal("20.00"), direction="OUT"
    )
    draft1 = TransactionClassification(
        atomic_txn_id=t1.id,
        rule_version_id=rule.id,
        account_id=exp_acc.id,
        tags={"category": "Utilities"},
        confidence_score=90,
        status=ClassificationStatus.DRAFT,
    )
    db.add(draft1)
    await db.flush()

    with (
        patch(
            "src.reconciliation.extension.auto_fill.create_entries_from_txns",
            AsyncMock(side_effect=RuntimeError("boom on k/N")),
        ),
        pytest.raises(RuntimeError, match="boom on k/N"),
    ):
        await auto_fill_default_statement_dispositions(db, stmt, test_user.id)

    await db.refresh(stmt)
    assert stmt.account_id is None
    entry_count = (
        await db.execute(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.user_id == test_user.id, JournalEntry.source_id.in_([t1.id, t2.id]))
        )
    ).scalar_one()
    trace_count = (
        await db.execute(
            select(func.count()).select_from(TraceRecordRow).where(TraceRecordRow.scope_id == str(test_user.id))
        )
    ).scalar_one()
    await db.refresh(draft1)
    assert entry_count == 0
    assert trace_count == 0
    assert draft1.status == ClassificationStatus.DRAFT
