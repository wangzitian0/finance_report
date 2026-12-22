from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from src.extraction import (
    BankStatementStatus,
    DocumentType,
    Stage1Status,
    TransactionDirection,
    effective_statement_transaction_filter,
    list_atomic_txn_source_document_ids_batch,
    resolve_statement_transactions,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.extension.statement_summary import resolve_custody_account_id
from src.extraction.orm.layer2 import AtomicTransaction, AtomicTransactionSourceDocument
from src.reconciliation.extension.consistency_checks import detect_duplicates
from tests.extraction._statement_run_helpers import make_account
from tests.factories import StatementSummaryFactory


async def _confirmed_doc(db, user_id, *, file_hash: str, account_id):
    doc = UploadedDocument(
        user_id=user_id,
        file_path=f"statements/{file_hash}.pdf",
        file_hash=file_hash,
        original_filename="dbs.pdf",
        document_type=DocumentType.BANK_STATEMENT,
    )
    db.add(doc)
    await db.flush()
    await StatementSummaryFactory.create_async(
        db,
        user_id,
        account_id=account_id,
        uploaded_document_id=doc.id,
        file_hash=file_hash,
        institution="DBS",
        account_last4="1234",
        currency="SGD",
        period_start=date(2024, 1, 1),
        period_end=date(2024, 1, 31),
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("1500.00"),
        status=BankStatementStatus.APPROVED if account_id is not None else BankStatementStatus.PARSED,
        stage1_status=Stage1Status.APPROVED if account_id is not None else Stage1Status.PENDING_REVIEW,
        balance_validated=account_id is not None,
    )
    return doc


def _atomic(db, user_id, *, source_documents, dedup_hash: str) -> AtomicTransaction:
    txn = AtomicTransaction(
        user_id=user_id,
        txn_date=date(2024, 1, 15),
        amount=Decimal("500.00"),
        direction=TransactionDirection.OUT,
        description="TRANSFER",
        currency="SGD",
        dedup_hash=dedup_hash,
        source_documents=source_documents,
    )
    db.add(txn)
    return txn


async def test_relational_source_document_readers_prefer_link_table_over_jsonb(db, test_user):
    acct1 = await make_account(db, test_user.id, name="Relational Bank 1")
    acct2 = await make_account(db, test_user.id, name="Relational Bank 2")
    doc1 = await _confirmed_doc(db, test_user.id, file_hash="hash-rel-1", account_id=acct1.id)
    doc2 = await _confirmed_doc(db, test_user.id, file_hash="hash-rel-2", account_id=acct2.id)
    stmt1 = (await db.execute(select(type(doc1)).where(type(doc1).id == doc1.id))).scalar_one()
    _ = stmt1

    from src.extraction.orm.statement_summary import StatementSummary

    summary1 = (
        await db.execute(select(StatementSummary).where(StatementSummary.uploaded_document_id == doc1.id))
    ).scalar_one()

    # Empty JSONB source_documents, populated only via atomic_transaction_source_documents
    txn1 = _atomic(db, test_user.id, source_documents=[], dedup_hash="dedup-rel-1")
    txn2 = _atomic(db, test_user.id, source_documents=[], dedup_hash="dedup-rel-2")
    await db.flush()
    db.add_all(
        [
            AtomicTransactionSourceDocument(
                atomic_txn_id=txn1.id,
                uploaded_document_id=doc1.id,
                doc_type=DocumentType.BANK_STATEMENT.value,
                ordinal=0,
            ),
            AtomicTransactionSourceDocument(
                atomic_txn_id=txn2.id,
                uploaded_document_id=doc2.id,
                doc_type=DocumentType.BANK_STATEMENT.value,
                ordinal=0,
            ),
        ]
    )
    await db.commit()

    assert await resolve_custody_account_id(db, txn1) == acct1.id
    assert await list_atomic_txn_source_document_ids_batch(db, [txn1, txn2]) == {
        txn1.id: [doc1.id],
        txn2.id: [doc2.id],
    }
    resolved = await resolve_statement_transactions(db, summary1)
    assert [t.id for t in resolved] == [txn1.id]
    filtered = (
        (
            await db.execute(
                select(AtomicTransaction.id).where(effective_statement_transaction_filter(test_user.id, summary1.id))
            )
        )
        .scalars()
        .all()
    )
    assert filtered == [txn1.id]
    # Different account scopes via relational link table -> not flagged as same-account duplicates
    assert await detect_duplicates(db, test_user.id) == []
