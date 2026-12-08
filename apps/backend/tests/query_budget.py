from __future__ import annotations
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession
from src.audit import JournalEntrySourceType
from src.extraction import BankStatementStatus, DocumentType, Stage1Status, TransactionDirection
from src.extraction.orm.layer1 import UploadedDocument
from src.reconciliation import ClassificationStatus, RuleType
from src.extraction.orm.layer2 import AtomicTransaction
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryAuthorityState,
    JournalEntryStatus,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reconciliation import ReconciliationStatus
from src.reconciliation.orm.reconciliation import ReconciliationMatch

SCAN_NODE_TYPES = frozenset({"Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan"})
FIRST_DAY = date(2026, 1, 1)


def _add_rows_read(node: dict, totals: Counter) -> None:
    if node.get("Node Type") in SCAN_NODE_TYPES and node.get("Relation Name"):
        read = (
            node.get("Actual Rows", 0)
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0)
        ) * node.get("Actual Loops", 1)
        totals[node["Relation Name"]] += read
    [_add_rows_read(child, totals) for child in node.get("Plans", [])]


def _sync_engine(target: Any) -> Engine:
    if hasattr(target, "sync_engine"):
        return target.sync_engine
    if hasattr(target, "bind") and target.bind is not None:
        bind = target.bind
        return bind.sync_engine if hasattr(bind, "sync_engine") else bind
    return target


@contextmanager
def capture_sql(
    target: Any,
    *,
    normalize: bool = False,
    transform: Callable[[str], str] | None = None,
    predicate: Callable[[str], bool] | None = None,
) -> Iterator[list[str]]:
    """Capture SQL statement strings issued against ``target`` via ``before_cursor_execute``."""
    statements: list[str] = []
    engine = _sync_engine(target)

    def _capture(_conn, _cursor, statement: str, *_args) -> None:
        text = re.sub(r"\s+", " ", statement).strip() if normalize else statement
        if transform is not None:
            text = transform(text)
        if predicate is None or predicate(text):
            statements.append(text)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _capture)


@contextmanager
def capture_sql_with_params(
    target: Any,
    *,
    predicate: Callable[[str], bool] | None = None,
) -> Iterator[list[tuple[str, Any]]]:
    """Capture ``(statement, parameters)`` pairs issued against ``target``."""
    captured: list[tuple[str, Any]] = []
    engine = _sync_engine(target)

    def _capture(_conn, _cursor, statement: str, parameters: Any, *_args) -> None:
        if predicate is None or predicate(statement):
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        yield captured
    finally:
        event.remove(engine, "before_cursor_execute", _capture)


async def rows_read_by[T](db_engine, action: Callable[[], Awaitable[T]]) -> tuple[Counter, T]:
    with capture_sql_with_params(
        db_engine, predicate=lambda s: s.lstrip().upper().startswith(("SELECT", "WITH"))
    ) as captured:
        result = await action()
    assert captured, "the action issued no SELECT statement"
    totals: Counter = Counter()
    async with db_engine.connect() as conn:
        await conn.exec_driver_sql("SET enable_seqscan = off")
        for statement, parameters in captured:
            plan = await conn.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters)
            _add_rows_read(plan.scalar_one()[0]["Plan"], totals)
    return (totals, result)


def _tenant_waves(user_id: UUID, *, entries: int, transactions: int) -> list[list]:
    now = datetime.now(UTC)
    bank = Account(id=uuid4(), user_id=user_id, name="Bank", code="1001", type=AccountType.ASSET, currency="SGD")
    card = Account(id=uuid4(), user_id=user_id, name="Card", code="2001", type=AccountType.LIABILITY, currency="SGD")
    salary = Account(id=uuid4(), user_id=user_id, name="Salary", code="4001", type=AccountType.INCOME, currency="SGD")
    spending = Account(
        id=uuid4(), user_id=user_id, name="Spending", code="5001", type=AccountType.EXPENSE, currency="SGD"
    )
    accounts = [bank, card, salary, spending]
    entry_rows: list = []
    line_rows: list = []
    for index in range(entries):
        entry = JournalEntry(
            id=uuid4(),
            user_id=user_id,
            entry_date=FIRST_DAY + timedelta(days=index % 365),
            memo=f"txn {index}",
            source_type=JournalEntrySourceType.MANUAL,
            decision_authority_state=JournalEntryAuthorityState.LEGACY_UNPROVEN,
            status=JournalEntryStatus.POSTED,
        )
        credit = salary if index % 2 else spending
        entry_rows.append(entry)
        [
            line_rows.append(
                JournalLine(
                    id=uuid4(),
                    journal_entry_id=entry.id,
                    account_id=account.id,
                    direction=direction,
                    amount=Decimal("100.00"),
                    currency="SGD",
                    created_at=now,
                    updated_at=now,
                )
            )
            for account, direction in ((bank, Direction.DEBIT), (credit, Direction.CREDIT))
        ]
    file_hash = uuid4().hex + uuid4().hex
    document = UploadedDocument(
        id=uuid4(),
        user_id=user_id,
        file_path=f"statements/{file_hash}.pdf",
        file_hash=file_hash,
        original_filename="tenant.pdf",
        document_type=DocumentType.BANK_STATEMENT,
    )
    statement = StatementSummary(
        id=uuid4(),
        user_id=user_id,
        account_id=bank.id,
        file_hash=file_hash,
        uploaded_document_id=document.id,
        institution="DBS",
        currency="SGD",
        period_start=FIRST_DAY,
        period_end=FIRST_DAY + timedelta(days=30),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("0.00"),
        status=BankStatementStatus.APPROVED,
        stage1_status=Stage1Status.APPROVED,
        confidence_score=95,
    )
    rule = ClassificationRule(
        id=uuid4(),
        user_id=user_id,
        created_by=user_id,
        version_number=1,
        effective_date=FIRST_DAY,
        is_active=False,
        rule_name=f"budget-{uuid4()}",
        rule_type=RuleType.ML_MODEL,
        rule_config={},
        tag_mappings={"category": "BUDGET"},
        default_account_id=spending.id,
    )
    transaction_rows: list = []
    dependent_rows: list = []
    marker = {"doc_id": str(document.id), "doc_type": DocumentType.BANK_STATEMENT.value}
    for index in range(transactions):
        transaction = AtomicTransaction(
            id=uuid4(),
            user_id=user_id,
            source_documents=[marker],
            txn_date=FIRST_DAY + timedelta(days=index % 28),
            description=f"Row {index}",
            amount=Decimal("5.00"),
            direction=TransactionDirection.OUT,
            currency="SGD",
            dedup_hash=uuid4().hex + uuid4().hex,
        )
        transaction_rows.append(transaction)
        dependent_rows.append(
            TransactionClassification(
                id=uuid4(),
                atomic_txn_id=transaction.id,
                rule_version_id=rule.id,
                account_id=spending.id,
                tags={"category": "BUDGET", "accepted_by_user": True},
                confidence_score=100,
                status=ClassificationStatus.APPLIED,
            )
        )
        dependent_rows.append(
            ReconciliationMatch(
                id=uuid4(),
                atomic_txn_id=transaction.id,
                journal_entry_ids=[],
                status=ReconciliationStatus.ACCEPTED,
                match_score=95,
                score_breakdown={},
            )
        )
    return [accounts + [document] + entry_rows, line_rows + [statement, rule] + transaction_rows, dependent_rows]


async def seed_tenant_rows(db: AsyncSession, user_id: UUID, *, entries: int, transactions: int) -> None:
    for wave in _tenant_waves(user_id, entries=entries, transactions=transactions):
        db.add_all(wave)
        await db.flush()
    await db.commit()


async def seed_other_tenants(db: AsyncSession, *, count: int, entries: int, transactions: int) -> None:
    users = [
        User(id=uuid4(), email=f"tenant-{index}-{uuid4()}@example.invalid", hashed_password="hashed")
        for index in range(count)
    ]
    db.add_all(users)
    await db.flush()
    waves = [_tenant_waves(user.id, entries=entries, transactions=transactions) for user in users]
    for wave_index in range(3):
        [db.add_all(tenant_waves[wave_index]) for tenant_waves in waves]
        await db.flush()
    await db.commit()
