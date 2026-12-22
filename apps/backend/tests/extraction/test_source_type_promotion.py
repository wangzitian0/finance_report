from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    JournalEntrySourceType,
    SourceTypeDowngradeError,
    is_user_data_source_type,
    normalize_source_type,
    promote_entries_source_type,
    promote_entry_source_type,
    source_type_rank,
    source_type_tiebreak_key,
    statement_source_values,
)
from src.extraction import BankStatementStatus, Stage1Status, TransactionDirection
from src.identity.extension.sql import User
from src.ledger import AccountType
from src.ledger.orm.journal import JournalEntry
from src.platform import DomainError
from src.request_context import RequestContext
from src.routers import statements as statements_router
from tests.extraction._statement_run_helpers import make_account
from tests.factories import AtomicTransactionFactory, StatementSummaryFactory, UploadedDocumentFactory

pytestmark = pytest.mark.asyncio


async def test_normalize_source_type_priority_and_tiebreak() -> None:
    manual, legacy, parsed = (
        JournalEntry(source_type=JournalEntrySourceType.MANUAL),
        JournalEntry(source_type="bank_statement"),
        JournalEntry(source_type=JournalEntrySourceType.AUTO_PARSED),
    )
    confirmed = JournalEntry(source_type=JournalEntrySourceType.USER_CONFIRMED)
    with pytest.raises(ValueError, match="bank_statement"):
        normalize_source_type("bank_statement")
    with pytest.raises(ValueError, match="bank_statement"):
        promote_entry_source_type(legacy, JournalEntrySourceType.AUTO_PARSED)
    with pytest.raises(SourceTypeDowngradeError):
        promote_entry_source_type(confirmed, JournalEntrySourceType.AUTO_MATCHED, preserve_higher=False)
    promote_entries_source_type([parsed, manual], JournalEntrySourceType.AUTO_MATCHED)
    entry_id = uuid4()
    ranked = JournalEntry(id=entry_id, source_type=JournalEntrySourceType.USER_CONFIRMED)
    assert (
        normalize_source_type(None),
        source_type_rank("bank_statement"),
        is_user_data_source_type("bank_statement"),
        source_type_rank("unknown"),
        is_user_data_source_type("unknown"),
        is_user_data_source_type(JournalEntrySourceType.SYSTEM),
        statement_source_values(),
        promote_entry_source_type(manual, JournalEntrySourceType.AUTO_PARSED),
        manual.source_type,
        confirmed.source_type,
        parsed.source_type,
        source_type_tiebreak_key(ranked),
    ) == (
        JournalEntrySourceType.MANUAL,
        0,
        False,
        0,
        False,
        False,
        ["auto_parsed", "auto_matched", "user_confirmed"],
        False,
        JournalEntrySourceType.MANUAL,
        JournalEntrySourceType.USER_CONFIRMED,
        JournalEntrySourceType.AUTO_MATCHED,
        (3, entry_id),
    )
