import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import DocumentType, TransactionDirection
from src.extraction.base.types import ExtractedTransactionRow
from src.extraction.extension.deduplication import DeduplicationService
from src.extraction.extension.transaction_identity import TransactionIdentityReviewRequired
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction
from tests.factories import AccountFactory, StatementSummaryFactory, UserFactory


async def _upsert(
    service,
    *,
    db,
    user_id,
    txn_date,
    amount,
    direction,
    description,
    currency,
    source_doc_id,
    source_doc_type,
    reference=None,
    balance_after=None,
):
    row = ExtractedTransactionRow(
        user_id=user_id,
        txn_date=txn_date,
        amount=amount,
        direction=direction.value,
        description=description,
        reference=reference,
        currency=currency,
        currency_unresolved=False,
        balance_after=balance_after,
        occurrence_index=0,
        dedup_hash=service.calculate_transaction_hash(
            user_id, txn_date, amount, direction, description, reference=reference, balance_after=balance_after
        ),
    )
    return await service.upsert_scoped_atomic_transaction(
        db=db, row=row, source_doc_id=source_doc_id, source_doc_type=source_doc_type
    )


def test_calculate_transaction_hash_determinism_and_dimensions():
    service, uid, d = DeduplicationService(), uuid4(), date(2024, 1, 15)
    h = lambda desc="Test Transaction", ref="REF123", amt=Decimal(
        "100.50"
    ), bal=None, occ=0: service.calculate_transaction_hash(
        uid, d, amt, TransactionDirection.IN, desc, reference=ref, balance_after=bal, occurrence_index=occ
    )
    assert len(h()) == 64 and all(c in "0123456789abcdef" for c in h())
    assert h() == h(desc="TEST TRANSACTION") and h(ref=None) == h(ref="")
    assert h(bal=Decimal("950.00")) != h(bal=Decimal("900.00"))
    assert h(bal=Decimal("950")) == h(bal=Decimal("950.00")) == h(bal=Decimal("950.000"))
    assert h(bal=Decimal("1750.00"), occ=0) != h(bal=Decimal("1750.00"), occ=1)
    assert h(occ=0) != h(occ=1) and h(amt=Decimal("50")) == h(amt=Decimal("50.00"))


async def test_upsert_scoped_atomic_transaction_handles_non_list_source_documents(db, test_user):
    service = DeduplicationService()
    txn = await _upsert(
        service,
        db=db,
        user_id=test_user.id,
        txn_date=date(2024, 2, 1),
        amount=Decimal("12.00"),
        direction=TransactionDirection.OUT,
        description="Bad source docs",
        currency="SGD",
        source_doc_id=uuid4(),
        source_doc_type=DocumentType.BANK_STATEMENT,
    )
    txn.source_documents = {"bad": "shape"}
    await db.flush()
    with pytest.raises(TransactionIdentityReviewRequired, match="review"):
        await _upsert(
            service,
            db=db,
            user_id=test_user.id,
            txn_date=date(2024, 2, 1),
            amount=Decimal("12.00"),
            direction=TransactionDirection.OUT,
            description="Bad source docs",
            currency="SGD",
            source_doc_id=uuid4(),
            source_doc_type=DocumentType.BROKERAGE_STATEMENT,
        )
