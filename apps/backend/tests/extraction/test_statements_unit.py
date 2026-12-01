from __future__ import annotations

import dataclasses
import inspect
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.extraction import (
    BankStatementStatus,
    DocumentType,
    UploadedDocument,
    create_statement_account_from_confirmation,
    effective_statement_transaction_filter,
)
from src.extraction.extension import statement_parsing_supervisor as supervisor
from src.extraction.extension import statement_pipeline
from src.extraction.extension.statement_parsing import handle_parse_failure
from src.extraction.extension.statement_posting import is_high_confidence_auto_approve_candidate
from src.extraction.orm.layer2 import AtomicTransaction
from src.identity import User
from src.routers import statements as statements_router
from tests.api._statement_router_fixtures import add_txn, build_statement

pytestmark = pytest.mark.asyncio


async def test_build_statement_storage_key_and_high_confidence_guards(test_user) -> None:
    sid = uuid4()
    assert (
        statements_router.build_statement_storage_key(
            statement_id=sid, file_hash="abcdef1234567890ffff", extension="PDF"
        ),
        statements_router.build_statement_storage_key(
            statement_id=sid, file_hash="abcdef1234567890ffff", extension="exe"
        ),
    ) == (f"statements/{sid}/abcdef1234567890.pdf", f"statements/{sid}/abcdef1234567890.bin")
    statement_pipeline.PENDING_PARSE_TASKS.clear()
    await statement_pipeline.wait_for_parse_tasks()

    stmt = build_statement(test_user.id, "hash_candidate_true", 85)
    stmt.status = BankStatementStatus.APPROVED
    r1 = is_high_confidence_auto_approve_candidate(stmt)
    stmt.confidence_score = 84
    r2 = is_high_confidence_auto_approve_candidate(stmt)
    stmt.confidence_score, stmt.balance_validated = 90, False
    r3 = is_high_confidence_auto_approve_candidate(stmt)
    stmt.balance_validated, stmt.status = True, BankStatementStatus.PARSED
    r4 = is_high_confidence_auto_approve_candidate(stmt)
    assert (r1, r2, r3, r4) == (True, False, False, False)


@pytest.mark.parametrize(
    ("rb_exc", "get_kwargs", "expect_get"),
    [
        (None, {"side_effect": Exception("DB completely down")}, True),
        (None, {"return_value": None}, True),
        (Exception("Rollback failed"), {"return_value": None}, False),
    ],
)
async def test_handle_parse_failure_resilience(db, rb_exc, get_kwargs, expect_get) -> None:
    mock_session = AsyncMock(spec=db)
    mock_session.rollback = AsyncMock(side_effect=rb_exc)
    mock_session.get = AsyncMock(**get_kwargs)
    mock_session.commit = AsyncMock()
    await handle_parse_failure(MagicMock(id=uuid4()), mock_session, message="parse error")
    mock_session.rollback.assert_awaited_once()
    if expect_get:
        mock_session.get.assert_awaited_once()


async def test_rejected_statement_transactions_excluded_and_user_isolation(db, test_user) -> None:
    statement = build_statement(test_user.id, "hash_rejected_leak_test", 80)
    statement.status = BankStatementStatus.REJECTED
    db.add(statement)
    await db.flush()
    txn = await add_txn(
        db,
        statement,
        txn_date=date(2025, 1, 15),
        description="Rejected statement transaction",
        amount=Decimal("50.00"),
        direction="IN",
    )
    await db.commit()
    scoped_txns = (
        await db.scalars(
            select(AtomicTransaction.id).where(effective_statement_transaction_filter(test_user.id, statement.id))
        )
    ).all()
    global_txns = (
        await db.scalars(select(AtomicTransaction.id).where(effective_statement_transaction_filter(test_user.id)))
    ).all()
    assert scoped_txns == [] and txn.id not in global_txns

    other_user = User(
        id=uuid4(),
        email=f"other_{uuid4().hex[:8]}@example.com",
        name="Other User",
        hashed_password="test_hashed_password",
    )
    db.add(other_user)
    await db.flush()
    other_doc = UploadedDocument(
        id=uuid4(),
        user_id=other_user.id,
        file_path="other_path.pdf",
        file_hash="other_hash_123",
        original_filename="other.pdf",
        document_type=DocumentType.BANK_STATEMENT,
    )
    db.add(other_doc)
    await db.flush()
    iso_stmt = build_statement(test_user.id, "statement_hash_456", 80)
    iso_stmt.uploaded_document_id = other_doc.id
    db.add(iso_stmt)
    await db.commit()
    assert await statement_pipeline.resolve_uploaded_document(db, iso_stmt, test_user.id) is None

    user_doc = UploadedDocument(
        id=uuid4(),
        user_id=test_user.id,
        file_path="user_path.pdf",
        file_hash="statement_hash_456",
        original_filename="user.pdf",
        document_type=DocumentType.BANK_STATEMENT,
    )
    db.add(user_doc)
    iso_stmt.uploaded_document_id = user_doc.id
    await db.commit()
    resolved_own = await statement_pipeline.resolve_uploaded_document(db, iso_stmt, test_user.id)
    assert resolved_own is not None and resolved_own.id == user_doc.id


async def test_create_statement_account_dedup_and_watchdog_removed(db, test_user) -> None:
    s1, s2 = (
        build_statement(test_user.id, "hash_confirm_dedup_1", 80),
        build_statement(test_user.id, "hash_confirm_dedup_2", 80),
    )
    for s in (s1, s2):
        s.account_id, s.institution, s.account_last4, s.currency = None, "Standard Chartered Bank", None, "SGD"
    db.add_all([s1, s2])
    await db.commit()
    a1 = await create_statement_account_from_confirmation(db, s1, test_user.id)
    a2 = await create_statement_account_from_confirmation(db, s2, test_user.id)
    assert (a1.name, a2.id, s2.account_id) == ("Standard Chartered Bank", a1.id, a1.id)
    assert "reset_for_retry" not in inspect.signature(statements_router._queue_statement_reparse).parameters
    assert not hasattr(supervisor, "reset_stale_parsing_jobs") and not hasattr(supervisor, "PARSING_STALE_THRESHOLD")


_PARSE_JOB = {
    "statement_id": "00000000-0000-0000-0000-000000000001",
    "run_id": "00000000-0000-0000-0000-000000000002",
    "filename": "a.pdf",
    "institution": "DBS",
    "user_id": "00000000-0000-0000-0000-000000000003",
    "account_id": None,
    "file_hash": "h",
    "storage_key": "statements/a.pdf",
    "request_id": "req",
}


def test_AC_llm_2953_no_caller_can_choose_a_model_for_a_parse() -> None:
    """The three model roles come from the environment: no job, run starter or public service method takes a model."""
    from src.extraction import ExtractionService, ParseJob, start_user_extract_run

    names = {"model", "force_model", "model_to_use"}
    assert not names & {f.name for f in dataclasses.fields(ParseJob)}
    assert not names & inspect.signature(start_user_extract_run).parameters.keys()
    assert not names & inspect.signature(statements_router._queue_statement_reparse).parameters.keys()
    chosen = {
        name: sorted(names & inspect.signature(fn).parameters.keys())
        for name, fn in inspect.getmembers(ExtractionService, inspect.isfunction)
        if not name.startswith("_") and names & inspect.signature(fn).parameters.keys()
    }
    assert chosen == {}


def test_AC_llm_2953_a_queued_parse_with_a_legacy_model_key_still_loads() -> None:
    """A job that the older release queued carries `model`. The durable worker must ignore it, not fail."""
    from src.extraction import ParseJob

    legacy = ParseJob.from_prefect_params({**_PARSE_JOB, "model": "vendor/legacy-model"})
    assert "model" not in legacy.to_prefect_params()
    assert legacy.to_prefect_params() == ParseJob.from_prefect_params(_PARSE_JOB).to_prefect_params()


async def test_validate_statement_balance_uses_quarantined_transactions_fallback(db, test_user) -> None:
    """Quarantined statements with empty formal rows compute calculated_closing from quarantined draft rows."""
    from src.extraction.extension.statement_validation import validate_balance_chain

    stmt = build_statement(test_user.id, "hash_quarantined_val", 35)
    stmt.currency = "USD"
    stmt.opening_balance = Decimal("3005.93")
    stmt.closing_balance = Decimal("6682.22")
    stmt.balance_validated = False
    stmt.extraction_metadata = {
        "quarantined_transactions": [
            {
                "source_row": 1,
                "txn_date": "2019-07-01",
                "description": "Deposit",
                "amount": "1000.00",
                "direction": "IN",
                "currency": "USD",
            },
            {
                "source_row": 2,
                "txn_date": "2019-07-02",
                "description": "Debit",
                "amount": "57.18",
                "direction": "OUT",
                "currency": "USD",
            },
        ]
    }
    db.add(stmt)
    await db.flush()
    res = await validate_balance_chain(db, statement_id=stmt.id, statement=stmt, transactions=[])
    assert Decimal(res["calculated_closing"]) == Decimal("3948.75")
    assert Decimal(res["closing_delta"]) == Decimal("2733.47")
    assert res["closing_match"] is False
    assert res["balance_valid"] is False


def test_compose_statement_list_item_preserves_is_brokerage_metadata():
    from src.extraction.base.issue_codes import StatementIssueCode
    from src.extraction.orm.statement_summary import StatementSummary
    from src.schemas.extraction import compose_statement_list_item_response

    now = datetime.now(UTC)
    summary = StatementSummary(
        user_id=uuid4(),
        account_id=uuid4(),
        file_hash="hash_brokerage_list",
        institution="Fidelity",
        status=BankStatementStatus.PARSED,
        confidence_score=75,
        balance_validated=True,
        extraction_metadata={"is_brokerage": True, "result_id": str(uuid4())},
    )
    summary.id = uuid4()
    summary.created_at = now
    summary.updated_at = now
    item = compose_statement_list_item_response(summary, None)
    assert StatementIssueCode.MISSING_BALANCES not in item.issue_codes

    summary.extraction_metadata = {"is_brokerage": False, "result_id": str(uuid4())}
    item_non_brokerage = compose_statement_list_item_response(summary, None)
    assert StatementIssueCode.MISSING_BALANCES in item_non_brokerage.issue_codes
