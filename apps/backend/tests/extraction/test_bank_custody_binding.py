from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from src.extraction import (
    BankStatementStatus,
    DocumentType,
    StatementEvidenceType,
    StatementSourceType,
    create_statement_account_from_confirmation,
    is_bank_custody_source,
    resolve_cash_flow_custody_ids,
    resolve_statement_posting_account,
)
from src.extraction.extension.custody_binding import resolve_bank_custody
from src.extraction.extension.service import ExtractionError
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.request_context import RequestContext
from src.routers.accounts import update_account
from src.schemas.account import AccountUpdate
from tests.extraction._statement_run_helpers import (
    custody_parse as parse,
    custody_payload as payload,
    make_account,
    verify_concurrent_first_custody_imports,
    verify_historical_custody_adoption_case,
    verify_invalid_custody_evidence_case,
)
from tests.factories import UserFactory, seed_parsed_statement


@pytest.mark.parametrize("condition", ["unique", "ambiguous", "foreign", "source_mismatch", "source_original"])
async def test_historical_custody_adoption(db, test_user, condition):
    await verify_historical_custody_adoption_case(db, test_user, condition)


async def test_archived_binding_rejected_parse_and_rollback_safety(db, test_user):
    rejected = await parse(db, test_user.id, closing_balance="9999")
    assert (
        rejected.status,
        rejected.account_id,
        await db.scalar(select(func.count()).select_from(Account).where(Account.user_id == test_user.id)),
        await db.scalar(text("SELECT count(*) FROM bank_custody_bindings")),
    ) == (BankStatementStatus.PARSED, None, 0, 0)

    with pytest.raises(RuntimeError, match="synthetic downstream failure"):
        async with db.begin_nested():
            await resolve_bank_custody(
                db, user_id=test_user.id, institution="DBS", account_last4="2468", currency="SGD"
            )
            raise RuntimeError("synthetic downstream failure")
    assert (
        await db.scalar(select(func.count()).select_from(Account).where(Account.user_id == test_user.id)),
        await db.scalar(text("SELECT count(*) FROM bank_custody_bindings")),
    ) == (0, 0)

    accepted = await parse(db, test_user.id)
    assert (
        (await parse(db, test_user.id, closing_balance="9999")).status,
        await db.get(Account, accepted.account_id) is not None,
        await db.scalar(text("SELECT count(*) FROM bank_custody_bindings")),
    ) == (BankStatementStatus.PARSED, True, 1)

    (await db.get(Account, accepted.account_id)).is_active = False
    await db.commit()
    with pytest.raises(ExtractionError, match="active|archived"):
        await parse(db, test_user.id)


@pytest.mark.parametrize("typed", [None, "bank", "brokerage"])
@pytest.mark.parametrize("document_kind", [None, DocumentType.BANK_STATEMENT, DocumentType.BROKERAGE_STATEMENT])
def test_bank_source_classification_is_shared(typed, document_kind):
    source = (
        None
        if typed is None
        else SimpleNamespace(
            source_type=StatementSourceType.BANK if typed == "bank" else StatementSourceType.BROKERAGE,
            evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        )
    )
    assert is_bank_custody_source(
        source, None if document_kind is None else SimpleNamespace(document_type=document_kind)
    ) is (typed == "bank" if typed is not None else document_kind is not DocumentType.BROKERAGE_STATEMENT)
