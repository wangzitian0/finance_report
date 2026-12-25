"""Shared reconciliation and posted-statement seeding helpers."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import BankStatementStatus, DocumentType, EconomicIntent, TransactionDirection
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.extension.review_queue import create_entry_from_txn
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from tests.api._statement_router_fixtures import (
    add_txn,
    build_statement,
    create_statement_account,
)
from tests.statement_ingestion import anchored_reviewed_posting_inputs


async def _seed_statement(
    db: AsyncSession, user_id, *, account_id, file_hash: str, status: BankStatementStatus = BankStatementStatus.PARSED
) -> UploadedDocument:
    doc = UploadedDocument(
        user_id=user_id,
        file_path=f"/tmp/{file_hash}.pdf",
        file_hash=file_hash,
        original_filename="test.pdf",
        document_type=DocumentType.BANK_STATEMENT,
    )
    db.add(doc)
    await db.flush()
    db.add(
        StatementSummary(
            user_id=user_id,
            account_id=account_id,
            uploaded_document_id=doc.id,
            file_hash=file_hash,
            institution="TestBank",
            account_last4="1234",
            currency="SGD",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            opening_balance=Decimal("0.00"),
            closing_balance=Decimal("0.00"),
            status=status,
        )
    )
    await db.flush()
    return doc


async def _seed_txn(
    db: AsyncSession,
    user_id,
    doc: UploadedDocument,
    *,
    description: str,
    amount: Decimal,
    direction: str,
    txn_date: date | None = None,
) -> AtomicTransaction:
    txn = AtomicTransaction(
        user_id=user_id,
        txn_date=txn_date or date.today(),
        description=description,
        amount=amount,
        direction=TransactionDirection(direction),
        currency="SGD",
        dedup_hash=uuid4().hex + uuid4().hex,
        source_documents=[{"doc_id": str(doc.id), "doc_type": DocumentType.BANK_STATEMENT.value}],
    )
    db.add(txn)
    await db.flush()
    return txn


async def _seed_approved_statement_with_txn(
    db,
    user_id,
    name: str = "DBS",
    amount: Decimal = Decimal("50.00"),
    description: str = "Payment",
    txn_date: date = date(2025, 1, 15),
    direction: str = "OUT",
):
    account = await create_statement_account(db, user_id, f"{name} Account")
    statement = build_statement(user_id, f"hash_{uuid4().hex[:8]}", 90)
    statement.status, statement.account_id = BankStatementStatus.APPROVED, account.id
    db.add(statement)
    await db.commit()
    txn = await add_txn(db, statement, txn_date=txn_date, description=description, amount=amount, direction=direction)
    db.add(txn)
    await db.commit()
    await db.refresh(txn)
    return account, statement, txn


async def _seed_approved_statement_with_posted_txn(
    db,
    user_id,
    name: str = "DBS",
    amount: Decimal = Decimal("50.00"),
    description: str = "Payment",
    txn_date: date = date(2025, 1, 15),
    direction: str = "OUT",
    intent: EconomicIntent = EconomicIntent.EXPENSE,
    source_type: JournalEntrySourceType = JournalEntrySourceType.AUTO_PARSED,
):
    account, statement, txn = await _seed_approved_statement_with_txn(
        db, user_id, name=name, amount=amount, description=description, txn_date=txn_date, direction=direction
    )
    decision, counter_account, source_decision, trace_emitter = await anchored_reviewed_posting_inputs(
        db, user_id=user_id, transaction=txn, intent=intent
    )
    entry = await create_entry_from_txn(
        db,
        txn,
        user_id=user_id,
        auto_post=True,
        source_type=source_type,
        disposition=decision,
        counter_account=counter_account,
        source_decision=source_decision,
        trace_emitter=trace_emitter,
        base_currency="SGD",
    )
    await db.flush()
    return account, statement, txn, entry
