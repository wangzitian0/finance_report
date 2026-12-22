from __future__ import annotations

import inspect
from typing import get_type_hints
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.extraction import BankStatementStatus, DocumentStatus, DocumentType, TransactionDirection
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.extension.deduplication import dual_write_layer2
from src.extraction.extension.source_lifecycle import (
    RetireStatementCommand,
    SourceIdentityCommand,
    resolve_source_identity,
    retire_statement,
)
from src.extraction.extension.statement_validation import _raise_if_balance_chain_invalid, validate_balance_chain
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.reviewed_statement_envelope import ReviewedStatementEnvelope, StatementExtractionResultRecord
from src.extraction.orm.statement_summary import StatementSummary
from src.request_context import RequestContext
from src.routers import statements as statements_router
from tests.extraction._statement_run_helpers import (
    lifecycle_atomic as _atomic,
    lifecycle_document as _document,
    lifecycle_history_fixture as _history_fixture,
    lifecycle_identity as _identity,
    lifecycle_summary as _summary,
    verify_counterfactual_404_matrix,
    verify_failure_and_retry_convergence,
    verify_two_sessions_share_identity_and_result,
)


@pytest.mark.uc("UC-08")
@pytest.mark.parametrize(
    ("file_hash", "declared", "txns", "check_key"),
    [
        (
            "per-currency-approval",
            [
                {"currency": "SGD", "opening": "0.00", "closing": "0.00"},
                {"currency": "USD", "opening": "0.00", "closing": "0.00"},
            ],
            [("SGD", TransactionDirection.IN, "10.00"), ("USD", TransactionDirection.OUT, "10.00")],
            "closing_match",
        ),
        (
            "legacy-scalar-multi-currency",
            None,
            [("SGD", TransactionDirection.IN, "10.00"), ("USD", TransactionDirection.OUT, "10.00")],
            "declared_balance",
        ),
        (
            "mismatched-primary-currency",
            [{"currency": "USD", "opening": "0.00", "closing": "0.00"}],
            [],
            "primary_only",
        ),
    ],
)
async def test_extraction_source_lifecycle_1_approval_is_per_currency(
    db: AsyncSession, test_user, file_hash, declared, txns, check_key
) -> None:
    doc = _document(test_user.id, file_hash=file_hash)
    db.add(doc)
    await db.flush()
    stmt = _summary(test_user.id, file_hash=doc.file_hash, uploaded_document_id=doc.id)
    stmt.currency_balances = declared
    db.add(stmt)
    db.add_all([_atomic(test_user.id, doc.id, currency=c, direction=d, amount=a) for c, d, a in txns])
    await db.flush()
    result = await validate_balance_chain(db, stmt.id)
    assert result["balance_valid"] is False
    if check_key == "primary_only":
        assert next(r for r in result["per_currency"] if r["currency"] == "SGD")["declared_balance"] is False
    else:
        assert {r["currency"] for r in result["per_currency"]} == {"SGD", "USD"} and all(
            r[check_key] is False for r in result["per_currency"]
        )
    with pytest.raises(ValueError, match="currency"):
        _raise_if_balance_chain_invalid(result)


async def test_extraction_source_lifecycle_6_7_8_10_guards_and_unsupported_types(
    db: AsyncSession, db_engine, test_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    await verify_failure_and_retry_convergence(db, db_engine, test_user, monkeypatch)
    await db.refresh(test_user)
    await verify_counterfactual_404_matrix(db, test_user)

    id_hints, ret_hints = get_type_hints(SourceIdentityCommand), get_type_hints(RetireStatementCommand)
    ann = str(inspect.signature(dual_write_layer2).parameters["transactions"].annotation)
    src = inspect.getsource(statements_router.delete_statement)
    assert (id_hints["user_id"], id_hints["document_type"], ret_hints["statement_id"], ret_hints["user_id"]) == (
        UUID,
        DocumentType,
        UUID,
        UUID,
    )
    assert "ExtractedTransactionRow" in ann and "dict" not in ann and "retire_statement(" in src
    assert all(bad not in src.casefold() for bad in ("delete_object", "db.delete", "purge"))

    for doc_type in ("tax_return", "payslip", "utility_bill", "crypto_wallet", "invoice"):
        with pytest.raises(ValueError, match=f"'{doc_type}' is not a valid DocumentType"):
            DocumentType(doc_type)
    with pytest.raises(TypeError, match="document_type must be a DocumentType"):
        SourceIdentityCommand(
            user_id=uuid4(),
            file_path="/tmp/tax_2024.pdf",
            file_hash="hash_12345",
            original_filename="tax_2024.pdf",
            document_type="tax_return",
        )
