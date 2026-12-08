"""Unit and database tests for brokerage import failure metadata helpers (#2648, #3328)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import BankStatementStatus
from src.extraction.extension.brokerage_import_failure import (
    BROKERAGE_IMPORT_FAILED_MESSAGE,
    BROKERAGE_IMPORT_FAILURE_KEY,
    brokerage_import_failure_reason,
    clear_brokerage_import_failure,
    record_brokerage_import_failure,
)
from src.extraction.orm.statement_summary import StatementSummary
from tests.factories import UserFactory


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("status", "metadata", "expected"),
    [
        (BankStatementStatus.PARSED, {BROKERAGE_IMPORT_FAILURE_KEY: {"reason": "Missing date"}}, "Missing date"),
        (BankStatementStatus.APPROVED, {BROKERAGE_IMPORT_FAILURE_KEY: {"reason": "Out of range"}}, "Out of range"),
        (BankStatementStatus.PARSING, {BROKERAGE_IMPORT_FAILURE_KEY: {"reason": "Hidden"}}, None),
        (BankStatementStatus.REJECTED, {BROKERAGE_IMPORT_FAILURE_KEY: {"reason": "Hidden"}}, None),
        (BankStatementStatus.RETIRED, {BROKERAGE_IMPORT_FAILURE_KEY: {"reason": "Hidden"}}, None),
        (BankStatementStatus.PARSED, None, None),
        (BankStatementStatus.PARSED, {BROKERAGE_IMPORT_FAILURE_KEY: {"reason": ""}}, None),
        (BankStatementStatus.PARSED, {BROKERAGE_IMPORT_FAILURE_KEY: "bad-shape"}, None),
    ],
)
def test_brokerage_import_failure_reason_filters_status_and_shape(
    status: BankStatementStatus,
    metadata: dict | None,
    expected: str | None,
) -> None:
    statement = SimpleNamespace(status=status, extraction_metadata=metadata)
    assert brokerage_import_failure_reason(statement) == expected  # type: ignore[arg-type]


async def test_record_and_clear_brokerage_import_failure_preserves_metadata_and_tenant_scope(
    db: AsyncSession,
    test_user,
) -> None:
    other_user = await UserFactory.create_async(db, email=f"import-fail-other-{uuid4()}@example.invalid")
    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=f"fail-rec-{uuid4().hex}",
        institution="Moomoo",
        currency="SGD",
        status=BankStatementStatus.PARSED,
        extraction_metadata={"is_brokerage": True, "keep": "value"},
    )
    other_stmt = StatementSummary(
        user_id=other_user.id,
        file_hash=f"fail-other-{uuid4().hex}",
        institution="Moomoo",
        currency="SGD",
        status=BankStatementStatus.PARSED,
        extraction_metadata={BROKERAGE_IMPORT_FAILURE_KEY: {"reason": "Other user error"}},
    )
    null_meta_stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=f"fail-null-{uuid4().hex}",
        institution="Moomoo",
        currency="SGD",
        status=BankStatementStatus.PARSED,
        extraction_metadata=None,
    )
    db.add_all([stmt, other_stmt, null_meta_stmt])
    await db.flush()

    long_reason = "  " + ("X" * 550) + "  "
    await record_brokerage_import_failure(
        db,
        statement_id=stmt.id,
        user_id=test_user.id,
        reason=long_reason,
        request_id="req-123",
    )
    await db.refresh(stmt)
    assert stmt.extraction_metadata["is_brokerage"] is True
    assert stmt.extraction_metadata["keep"] == "value"
    recorded = stmt.extraction_metadata[BROKERAGE_IMPORT_FAILURE_KEY]
    assert len(recorded["reason"]) == 500
    assert recorded["request_id"] == "req-123"
    assert isinstance(recorded["failed_at"], str) and recorded["failed_at"]
    assert brokerage_import_failure_reason(stmt) == "X" * 500

    # Blank reason uses default server-fault fallback message on NULL metadata
    await record_brokerage_import_failure(
        db,
        statement_id=null_meta_stmt.id,
        user_id=test_user.id,
        reason="   ",
        request_id=None,
    )
    await db.refresh(null_meta_stmt)
    assert brokerage_import_failure_reason(null_meta_stmt) == BROKERAGE_IMPORT_FAILED_MESSAGE

    # Cross-user clear must not mutate other_user's record
    await clear_brokerage_import_failure(db, statement_id=other_stmt.id, user_id=test_user.id)
    await db.refresh(other_stmt)
    assert brokerage_import_failure_reason(other_stmt) == "Other user error"

    # Owner clear removes only BROKERAGE_IMPORT_FAILURE_KEY and preserves sibling keys
    await clear_brokerage_import_failure(db, statement_id=stmt.id, user_id=test_user.id)
    await db.refresh(stmt)
    assert BROKERAGE_IMPORT_FAILURE_KEY not in stmt.extraction_metadata
    assert stmt.extraction_metadata == {"is_brokerage": True, "keep": "value"}

    # Repeating clear when absent is a safe no-op
    await clear_brokerage_import_failure(db, statement_id=stmt.id, user_id=test_user.id)
    assert brokerage_import_failure_reason(stmt) is None
