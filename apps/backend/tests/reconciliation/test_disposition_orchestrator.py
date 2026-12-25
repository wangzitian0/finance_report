"""Tests for disposition_orchestrator."""

import pytest
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.composition import compose_financial_trace_emitter
from src.extraction import (
    BankStatementStatus,
    DispositionMode,
    Stage1Status,
    TransactionDirection,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation import ClassificationStatus, RuleType
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import (
    AccountType,
    Direction,
    rows_to_confirm,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation import (
    orchestrate_statement_disposition,
)


async def _counter_account(db: AsyncSession, txn: AtomicTransaction, bank: Account) -> str:
    return (
        await db.execute(
            select(Account.name)
            .join(JournalLine, JournalLine.account_id == Account.id)
            .join(JournalEntry, JournalEntry.id == JournalLine.journal_entry_id)
            .where(JournalEntry.source_id == txn.id, Account.id != bank.id)
        )
    ).scalar_one()


async def test_a_low_score_is_booked_in_general_and_marked(db: AsyncSession, test_user) -> None:
    bank_acc = Account(
        user_id=test_user.id,
        name="DBS Savings *4321",
        type=AccountType.ASSET,
        currency="SGD",
        is_active=True,
    )
    db.add(bank_acc)
    await db.flush()

    stmt = StatementSummary(
        id=uuid4(),
        user_id=test_user.id,
        account_id=bank_acc.id,
        file_hash=uuid4().hex,
        institution="DBS Bank",
        account_last4="4321",
        currency="SGD",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("920.00"),
        status=BankStatementStatus.APPROVED,
        stage1_status=Stage1Status.APPROVED,
        balance_validated=True,
        created_at=datetime.now(UTC),
    )
    txn = AtomicTransaction(
        id=uuid4(),
        user_id=test_user.id,
        txn_date=date(2026, 5, 10),
        amount=Decimal("80.00"),
        currency="SGD",
        direction=TransactionDirection.OUT,
        description="UNKNOWN POS 9912",
        dedup_hash=uuid4().hex,
        source_documents=[],
    )
    rule = ClassificationRule(
        id=uuid4(),
        user_id=test_user.id,
        rule_name="LLM Classifier",
        version_number=1,
        effective_date=date(2026, 5, 1),
        rule_type=RuleType.ML_MODEL,
        rule_config={},
        is_active=True,
        created_by=test_user.id,
    )
    db.add_all([stmt, txn, rule])
    await db.flush()
    db.add(
        TransactionClassification(
            id=uuid4(),
            atomic_txn_id=txn.id,
            rule_version_id=rule.id,
            confidence_score=45,  # < 60: nobody is sure
            tags={"category": "DINING"},
            status=ClassificationStatus.APPLIED,
        )
    )
    await db.flush()

    outcome = await orchestrate_statement_disposition(
        db,
        statement=stmt,
        user_id=test_user.id,
        disposition_mode=DispositionMode.ENFORCE,
        trace_emitter=compose_financial_trace_emitter(db),
        transactions=[txn],
        preloaded_bank_account=bank_acc,
        base_currency="SGD",
    )
    assert (outcome.status.value, outcome.created_count) == ("posted", 1)
    assert [row.row_id for row in await rows_to_confirm(db, test_user.id)] == [txn.id]
    assert await _counter_account(db, txn, bank_acc) == "General Expense (SGD)"


async def test_a_suggestion_without_a_score_is_not_taken(db: AsyncSession, test_user) -> None:
    bank_acc = Account(
        user_id=test_user.id, name="DBS Unscored *1111", type=AccountType.ASSET, currency="SGD", is_active=True
    )
    dining_acc = Account(
        user_id=test_user.id, name="Expense - Dining", type=AccountType.EXPENSE, currency="SGD", is_active=True
    )
    db.add_all([bank_acc, dining_acc])
    await db.flush()

    stmt = StatementSummary(
        id=uuid4(),
        user_id=test_user.id,
        account_id=bank_acc.id,
        file_hash=uuid4().hex,
        institution="DBS Bank",
        account_last4="1111",
        currency="SGD",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        opening_balance=Decimal("500.00"),
        closing_balance=Decimal("480.00"),
        status=BankStatementStatus.APPROVED,
        stage1_status=Stage1Status.APPROVED,
        balance_validated=True,
        created_at=datetime.now(UTC),
    )
    txn = AtomicTransaction(
        id=uuid4(),
        user_id=test_user.id,
        txn_date=date(2026, 5, 12),
        amount=Decimal("20.00"),
        currency="SGD",
        direction=TransactionDirection.OUT,
        description="UNSCORED CAFE",
        dedup_hash=uuid4().hex,
        source_documents=[],
    )
    rule = ClassificationRule(
        id=uuid4(),
        user_id=test_user.id,
        rule_name="LLM Classifier",
        version_number=1,
        effective_date=date(2026, 5, 1),
        rule_type=RuleType.ML_MODEL,
        rule_config={},
        is_active=True,
        created_by=test_user.id,
    )
    db.add_all([stmt, txn, rule])
    await db.flush()
    db.add(
        TransactionClassification(
            id=uuid4(),
            atomic_txn_id=txn.id,
            rule_version_id=rule.id,
            account_id=dining_acc.id,
            confidence_score=None,
            tags={},
            status=ClassificationStatus.APPLIED,
        )
    )
    await db.flush()

    outcome = await orchestrate_statement_disposition(
        db,
        statement=stmt,
        user_id=test_user.id,
        disposition_mode=DispositionMode.ENFORCE,
        trace_emitter=compose_financial_trace_emitter(db),
        transactions=[txn],
        preloaded_bank_account=bank_acc,
        base_currency="SGD",
    )
    assert (outcome.status.value, outcome.created_count) == ("posted", 1)
    assert [row.row_id for row in await rows_to_confirm(db, test_user.id)] == [txn.id]
    assert await _counter_account(db, txn, bank_acc) == "General Expense (SGD)"
