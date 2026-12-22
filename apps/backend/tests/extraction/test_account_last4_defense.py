import hashlib
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import create_session_maker_from_db
from src.extraction import (
    BankStatementStatus,
    DocumentSource,
    ExtractionMethod,
    ParseJob,
    RetryableStatementIngestionError,
    StatementEvidenceType,
)
from src.extraction.base.normalization_engine import compute_transaction_identity_hash, sanitize_account_last4
from src.extraction.extension.result_contract import build_statement_extraction_result
from src.extraction.extension.service import ExtractionService
from src.extraction.extension.statement_parsing import handle_parse_failure
from src.extraction.orm.statement_summary import StatementSummary
from tests.extraction._statement_run_helpers import make_account
from tests.factories import StatementSummaryFactory
from tests.statement_ingestion import (
    execute_statement_ingestion as parse_statement_background,
    parse_and_load_statement_projection,
    run_for,
)


@pytest.mark.parametrize("fail_commit", [False, True])
async def test_background_task_dirty_last4_and_commit_failure(db, test_user, monkeypatch, fail_commit):
    sid, uid = uuid4(), test_user.id
    account = await make_account(db, uid, f"DBS {uuid4().hex[:8]}")
    db.add(
        StatementSummaryFactory.build(
            id=sid, user_id=uid, status=BankStatementStatus.PARSING, file_hash=f"bg_{sid.hex[:8]}", institution="DBS"
        )
    )
    await db.commit()
    original_commit, armed = AsyncSession.commit, False

    async def maybe_fail_commit(session_self):
        nonlocal armed
        if armed:
            armed = False
            raise RuntimeError("Simulated DB commit failure")
        return await original_commit(session_self)

    if fail_commit:
        monkeypatch.setattr(AsyncSession, "commit", maybe_fail_commit)

    async def mock_extract(*_args, **_kwargs):
        return ([], None)

    async def mock_materialize(*args, **kwargs):
        nonlocal armed
        session = kwargs["db"]
        summary = await session.get(StatementSummary, sid)
        (
            summary.account_last4,
            summary.account_id,
            summary.currency,
            summary.period_start,
            summary.period_end,
            summary.opening_balance,
            summary.closing_balance,
            summary.confidence_score,
            summary.balance_validated,
            summary.validation_error,
            summary.status,
        ) = (
            "5533",
            account.id,
            "SGD",
            date(2025, 1, 1),
            date(2025, 1, 31),
            Decimal("1000.00"),
            Decimal("1000.00"),
            90,
            True,
            None,
            BankStatementStatus.APPROVED,
        )
        res = build_statement_extraction_result(
            source=args[1],
            file_type="pdf",
            statement=summary,
            transactions=[],
            provider_payload={"transactions": []},
            model="fixture-model",
            provider="fixture-provider",
            method=ExtractionMethod.GOLDEN_FIXTURE,
            is_brokerage=False,
            evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
            positions=[],
        )
        await session.flush()
        armed = fail_commit
        return [res]

    monkeypatch.setattr("src.extraction.extension.service.ExtractionService.extract_document_slices", mock_extract)
    monkeypatch.setattr(
        "src.extraction.extension.service.ExtractionService.materialize_extracted_slices", mock_materialize
    )
    job = ParseJob(
        statement_id=sid,
        run_id=await run_for(db, sid),
        filename="test.pdf",
        institution="DBS",
        user_id=uid,
        account_id=account.id,
        file_hash=f"bg_{sid.hex[:8]}",
        storage_key="test_path",
    )
    if fail_commit:
        with pytest.raises(RetryableStatementIngestionError, match="Simulated DB commit failure"):
            await parse_statement_background(job=job, content=b"dummy", session_maker=create_session_maker_from_db(db))
        db.expire_all()
        assert ((s := await db.get(StatementSummary, sid)).status, s.validation_error) == (
            BankStatementStatus.PARSING,
            None,
        )
    else:
        await parse_statement_background(job=job, content=b"dummy", session_maker=create_session_maker_from_db(db))
        db.expire_all()
        assert (
            (s := await db.get(StatementSummary, sid)).status,
            s.account_last4,
            s.confidence_score,
            s.balance_validated,
        ) == (BankStatementStatus.APPROVED, "5533", 90, True)


async def test_deterministic_bug_fails_fast_without_retries(db, test_user, monkeypatch):
    """#3279 Class C: deterministic code/data bugs fail StatementRun immediately without burning retries."""
    from src.composition import compose_statement_posting_dependencies
    from src.extraction import RunState, StatementIngestionStatus
    from src.extraction.extension.statement_parsing import StatementIngestionUseCase
    from src.extraction.orm.statement_run import StatementRun
    from tests.extraction._statement_run_helpers import make_run_statement

    stmt = await make_run_statement(db, test_user, status=BankStatementStatus.PARSING)
    stmt_id = stmt.id
    file_hash = stmt.file_hash
    run_id = await run_for(db, stmt_id)
    await db.commit()

    sleep_calls: list[float] = []

    class BrokenService:
        last_run_diagnostics = None
        last_slice_diagnostics = None

        async def parse_documents(self, *_args, **_kwargs):
            raise KeyError("missing_required_internal_key")

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    async def fake_load(_key: str) -> bytes:
        return b"dummy"

    async def noop_brokerage(**_kwargs) -> None:
        return None

    use_case = StatementIngestionUseCase(
        session_maker=create_session_maker_from_db(db),
        content_loader=fake_load,
        extraction_service_factory=BrokenService,
        posting_dependencies=compose_statement_posting_dependencies(),
        brokerage_router=noop_brokerage,
        trace_emitter_factory=lambda _s: None,
        clock=lambda: 0.0,
        sleep=fake_sleep,
    )
    job = ParseJob(
        statement_id=stmt_id,
        run_id=run_id,
        filename="broken.pdf",
        institution="DBS",
        user_id=test_user.id,
        account_id=None,
        file_hash=file_hash,
        storage_key="test_path",
    )
    outcome = await use_case.execute(job, content=b"dummy")
    assert outcome.status is StatementIngestionStatus.SOURCE_REJECTED
    assert sleep_calls == []
    db.expire_all()
    run = await db.get(StatementRun, run_id)
    refreshed = await db.get(StatementSummary, stmt_id)
    assert run is not None and run.state is RunState.FAILED
    assert refreshed is not None and refreshed.status is BankStatementStatus.REJECTED
