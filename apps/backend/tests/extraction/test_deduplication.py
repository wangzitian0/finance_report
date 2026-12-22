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
