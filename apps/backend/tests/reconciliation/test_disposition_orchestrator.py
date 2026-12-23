"""Tests for StatementApproved event, disposition_orchestrator, and multi-account splits."""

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
    StatementApproved,
    TransactionDirection,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation import ClassificationStatus, RuleType
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.extraction.orm.layer2 import AtomicTransaction
from src.ledger import (
    AccountType,
    Direction,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalLine
from src.platform.extension.sql import OutboxRecord
from src.reconciliation import (
    SplitDispositionLeg,
    orchestrate_statement_disposition,
    submit_split_disposition,
)


async def test_low_confidence_classification_routes_to_stage2_review_instead_of_misc_expense(
    db: AsyncSession, test_user
) -> None:
    bank_acc = Account(
        user_id=test_user.id,
        name="DBS Savings *4321",
        type=AccountType.ASSET,
        currency="SGD",
        is_active=True,
    )
    misc_acc = Account(
        user_id=test_user.id,
        name="Miscellaneous Expense",
        type=AccountType.EXPENSE,
        currency="SGD",
        is_active=True,
    )
    db.add_all([bank_acc, misc_acc])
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
            account_id=misc_acc.id,
            confidence_score=45,  # < 60: must NEVER auto-book into Miscellaneous Expense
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
    assert outcome.status.value == "review_required"
    assert any("low_confidence" in reason for reason in outcome.review_reasons)


@pytest.mark.uc("UC-24")
async def test_submit_split_disposition_posts_payroll_split_via_balanced_command(db: AsyncSession, test_user) -> None:
    bank_acc = Account(user_id=test_user.id, name="Main Bank", type=AccountType.ASSET, currency="SGD", is_active=True)
    salary_acc = Account(
        user_id=test_user.id, name="Salary Income", type=AccountType.INCOME, currency="SGD", is_active=True
    )
    tax_acc = Account(user_id=test_user.id, name="Income Tax", type=AccountType.EXPENSE, currency="SGD", is_active=True)
    cpf_acc = Account(user_id=test_user.id, name="Employee CPF", type=AccountType.ASSET, currency="SGD", is_active=True)
    db.add_all([bank_acc, salary_acc, tax_acc, cpf_acc])
    await db.flush()

    stmt = StatementSummary(
        id=uuid4(),
        user_id=test_user.id,
        account_id=bank_acc.id,
        file_hash=uuid4().hex,
        institution="DBS Bank",
        account_last4="9988",
        currency="SGD",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("4000.00"),
        status=BankStatementStatus.APPROVED,
        stage1_status=Stage1Status.APPROVED,
        balance_validated=True,
    )
    txn = AtomicTransaction(
        id=uuid4(),
        user_id=test_user.id,
        txn_date=date(2026, 5, 25),
        amount=Decimal("4000.00"),
        currency="SGD",
        direction=TransactionDirection.IN,
        description="GIRO PAYROLL ACME",
        dedup_hash=uuid4().hex,
        source_documents=[],
    )
    db.add_all([stmt, txn])
    await db.flush()

    entry = await submit_split_disposition(
        db,
        user_id=test_user.id,
        transaction=txn,
        bank_account=bank_acc,
        base_currency="SGD",
        memo="May Payroll Gross-to-Net Split",
        legs=[
            SplitDispositionLeg(role="salary", account=salary_acc, amount=Decimal("5000.00"), direction="CREDIT"),
            SplitDispositionLeg(role="tax", account=tax_acc, amount=Decimal("400.00"), direction="DEBIT"),
            SplitDispositionLeg(role="cpf", account=cpf_acc, amount=Decimal("600.00"), direction="DEBIT"),
        ],
    )
    lines = (await db.execute(select(JournalLine).where(JournalLine.journal_entry_id == entry.id))).scalars().all()
    assert len(lines) == 4
    debits = sum(line.amount for line in lines if line.direction == Direction.DEBIT)
    credits = sum(line.amount for line in lines if line.direction == Direction.CREDIT)
    assert debits == Decimal("5000.00") and credits == Decimal("5000.00")


async def test_statement_approved_event_serializes_cleanly(db: AsyncSession, test_user) -> None:
    from src.platform import OutboxEventBus

    ev = StatementApproved.create(
        statement_id=uuid4(),
        user_id=test_user.id,
        account_id=uuid4(),
        currency="SGD",
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        transaction_ids=(uuid4(),),
    )
    OutboxEventBus(db, source_pkg="extraction").publish(ev)
    await db.flush()
    rows = (
        (
            await db.execute(
                select(OutboxRecord).where(
                    OutboxRecord.source_pkg == "extraction",
                    OutboxRecord.event_type == "extraction.StatementApproved",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].status == "pending"


async def test_unscored_classification_fails_closed_to_stage2_review(db: AsyncSession, test_user) -> None:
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
    assert outcome.status.value == "review_required"
    assert any("low_confidence_requires_stage2_review" in reason for reason in outcome.review_reasons)
