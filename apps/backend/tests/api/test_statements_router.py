from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import status
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.extraction import (
    BankStatementStatus,
    DocumentSource,
    DocumentStatus,
    DocumentType,
    ExtractedTransactionRow,
    ExtractionError,
    ParseJob,
    Stage1Status,
    TransactionDirection,
    get_current_statement_extraction_result,
    load_evidence_lineage,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.extension import (
    statement_parsing as statement_parsing_mod,
    statement_pipeline,
    statement_validation as statement_validation_mod,
)
from src.extraction.extension.deduplication import DeduplicationService
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import JournalEntryStatus
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.runtime import StorageError
from tests.api._statement_router_fixtures import (
    _compose_mock_ingestion,
    add_statement,
    build_statement,
    create_statement_account,
    failing_storage,
    persist_mock_result,
    seed_uploaded_document,
)
from tests.api.conftest import DummyStorage
from tests.extraction._statement_run_helpers import make_account
from tests.factories import AccountFactory, UserFactory

pytestmark = pytest.mark.asyncio


def _post_upload(
    client: AsyncClient,
    filename: str,
    content: bytes,
    *,
    institution: str | None = "DBS",
    account_id=None,
):
    data = {k: str(v) for k, v in (("institution", institution), ("account_id", account_id)) if v is not None}
    return client.post(
        "/statements",
        files={"file": (filename, content, "text/csv" if filename.endswith(".csv") else "application/pdf")},
        data=data,
    )


def _patch_parse_document(
    monkeypatch, test_user_id, *, confidence_score=90, transactions=None, side_effect=None, modifier=None
):
    if side_effect is not None:
        monkeypatch.setattr(
            statement_parsing_mod.ExtractionService, "extract_document_slices", AsyncMock(side_effect=side_effect)
        )
        return

    async def fake_extract(self, source: DocumentSource, *_args, **_kw):
        return ([], None)

    async def fake_materialize(
        self, source: DocumentSource, _slices, *, split_meta_agreed=None, user_id, db=None, **_kw
    ):
        stmt = build_statement(
            test_user_id,
            source.content_hash,
            confidence_score=confidence_score(source.content_hash) if callable(confidence_score) else confidence_score,
        )
        if modifier:
            modifier(stmt, source)
        return [await persist_mock_result(db, source=source, statement=stmt, transactions=transactions or [])]

    monkeypatch.setattr(statement_parsing_mod.ExtractionService, "extract_document_slices", fake_extract)
    monkeypatch.setattr(statement_parsing_mod.ExtractionService, "materialize_extracted_slices", fake_materialize)


@pytest.mark.uc("UC-09")
async def test_upload_statement_duplicate(client: AsyncClient, monkeypatch, storage_stub, test_user):
    _patch_parse_document(monkeypatch, test_user.id)
    assert (await _post_upload(client, "statement.pdf", b"duplicate-statement")).status_code == status.HTTP_202_ACCEPTED
    await statement_pipeline.wait_for_parse_tasks()
    assert (await _post_upload(client, "statement.pdf", b"duplicate-statement")).status_code == status.HTTP_409_CONFLICT


async def test_pending_review_and_decisions(client: AsyncClient, db, monkeypatch, storage_stub, test_user):
    contents = [b"review-70", b"review-90"]
    score_by_hash = {hashlib.sha256(c).hexdigest(): s for c, s in zip(contents, [70, 90])}
    _patch_parse_document(
        monkeypatch,
        test_user.id,
        confidence_score=lambda h: score_by_hash[h],
        modifier=lambda s, _: setattr(s, "closing_balance", Decimal("100.00")),
    )
    account = await create_statement_account(db, test_user.id, "Review Queue Account")
    await db.commit()
    created_ids = [
        (await _post_upload(client, f"statement-{i}.pdf", c, account_id=account.id)).json()["id"]
        for i, c in enumerate(contents)
    ]
    await statement_pipeline.wait_for_parse_tasks()
    pending = (await client.get("/statements/pending-review")).json()
    assert pending["total"] == 2 and {item["id"] for item in pending["items"]} == set(created_ids)

    statement_id = created_ids[0]
    source_result = await get_current_statement_extraction_result(db, user_id=test_user.id, statement_id=statement_id)
    envelope_resp = await client.post(
        f"/statements/{statement_id}/review-envelopes",
        json={
            "source_result_digest": source_result.content_digest,
            "account_id": str(account.id),
            "currency": "SGD",
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "opening_balance": "100.00",
            "closing_balance": "100.00",
            "rationale": "Reviewed the dormant original source and confirmed its balances.",
        },
    )
    assert envelope_resp.status_code == status.HTTP_200_OK
    approved, _ = await statement_validation_mod.approve_statement_with_transactions(db, statement_id, test_user.id)
    await db.commit()
    assert approved.status == BankStatementStatus.APPROVED
    rejected = await statement_validation_mod.reject_statement(db, statement_id, test_user.id, reason="Incorrect data")
    await db.commit()
    assert rejected.status == BankStatementStatus.REJECTED


@pytest.mark.uc("UC-09")
async def test_upload_statement_releases_db_transaction_during_s3_and_handles_concurrent_duplicate(
    client: AsyncClient, db, db_engine, monkeypatch, test_user
):
    """Verify S3 upload runs with no checked-out DB connection and concurrent duplicates return 409 with S3 cleanup."""
    from fastapi.concurrency import run_in_threadpool as orig_run_in_threadpool
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.database import get_session_maker
    from src.routers.statements import ingestion as ingestion_router

    _patch_parse_document(monkeypatch, test_user.id)
    account = await create_statement_account(db, test_user.id, "S3 Release Check")
    await db.commit()
    await db.close()

    sessions: list[AsyncSession] = []
    in_tx_during_s3: list[bool] = []
    checked_out_during_s3: list[int] = []
    uploaded_keys: list[str] = []
    deleted_keys: list[str] = []
    concurrent_dup_hash: str | None = None

    class SpyStorage(DummyStorage):
        def upload_bytes(self, *, key: str, content: bytes, content_type: str | None = None) -> None:
            uploaded_keys.append(key)

        def delete_object(self, key: str) -> None:
            deleted_keys.append(key)

    monkeypatch.setattr("src.routers.statements.StorageService", SpyStorage)

    async def spy_run_in_threadpool(fn, *args, **kwargs):
        if getattr(fn, "__name__", None) == "upload_bytes":
            assert sessions, "Expected request DB session to be opened before upload_bytes"
            in_tx_during_s3.append(sessions[-1].in_transaction())
            checked_out_during_s3.append(db_engine.sync_engine.pool.checkedout())
            result = await orig_run_in_threadpool(fn, *args, **kwargs)
            if concurrent_dup_hash is not None:
                maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
                async with maker() as concurrent_db:
                    await add_statement(concurrent_db, test_user.id, concurrent_dup_hash, confidence=90)
                    await concurrent_db.commit()
            return result
        return await orig_run_in_threadpool(fn, *args, **kwargs)

    monkeypatch.setattr("src.routers.statements.run_in_threadpool", spy_run_in_threadpool)

    real_maker = get_session_maker()

    class _TrackingSessionCtx:
        def __init__(self) -> None:
            self._cm = real_maker()

        async def __aenter__(self) -> AsyncSession:
            session = await self._cm.__aenter__()
            sessions.append(session)
            return session

        async def __aexit__(self, exc_type, exc, tb) -> bool | None:
            return await self._cm.__aexit__(exc_type, exc, tb)

    monkeypatch.setattr(ingestion_router, "get_session_maker", lambda: _TrackingSessionCtx)

    ok_resp = await _post_upload(
        client,
        "s3-release.pdf",
        b"release-tx-content",
        account_id=account.id,
    )
    assert ok_resp.status_code == status.HTTP_202_ACCEPTED
    await statement_pipeline.wait_for_parse_tasks()
    assert in_tx_during_s3 == [False]
    assert checked_out_during_s3 == [0]
    assert len(uploaded_keys) == 1 and deleted_keys == []

    dup_bytes = b"concurrent-dup-content"
    concurrent_dup_hash = hashlib.sha256(dup_bytes).hexdigest()
    dup_resp = await _post_upload(
        client,
        "concurrent-dup.pdf",
        dup_bytes,
        account_id=account.id,
    )
    assert dup_resp.status_code == status.HTTP_409_CONFLICT
    assert "duplicate statement upload" in dup_resp.json()["detail"].lower()
    assert in_tx_during_s3 == [False, False]
    assert checked_out_during_s3 == [0, 0]
    assert len(uploaded_keys) == 2 and deleted_keys == [uploaded_keys[1]]


async def test_review_endpoint_exposes_multicaliber_observations_and_reconciliation(
    client: AsyncClient, db, db_engine, test_user
) -> None:
    from uuid import uuid4

    from src.extraction.base.result import (
        ExtractionMethod,
        SourceProvenance,
        StatementBalanceFact,
        StatementEvidenceType,
        StatementExtractionResult,
        StatementSourceType,
    )
    from src.extraction.base.run_vocabulary import ExtractionCaliber
    from src.extraction.extension.reviewed_statement_envelope import (
        persist_caliber_observation_result,
        persist_statement_extraction_result,
    )

    stmt = await add_statement(db, test_user.id, "c" * 64, confidence=88)
    stmt.extraction_metadata = {
        "is_brokerage": False,
        "caliber_reconciliation": {
            "agreed": False,
            "calibers_checked": ["header_summary", "line_items"],
            "header_closing_match": False,
            "header_vs_rows_meta_match": True,
            "chain_break_index": 1,
            "discrepancy_pages": [2],
            "review_reasons": ["Page 2 carry-forward mismatch of 100.00"],
            "checkpoint_breaks": [
                {"page_numbers": [2], "reason": "carry_forward_mismatch", "expected_delta": "100.00"}
            ],
        },
    }
    prov = SourceProvenance(
        intake_mode="pdf_vision",
        method=ExtractionMethod.LIVE_LLM,
        provider="zai",
        model="glm-5.3-flash",
    )
    header_res = StatementExtractionResult.create(
        producer_version="test-phase2c",
        source_content_digest="d" * 64,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="DBS",
        account_last4="1234",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
        balances=(StatementBalanceFact(currency="SGD", opening=Decimal("1000.00"), closing=Decimal("2000.00")),),
        transactions=(),
        positions=(),
        confidence=Decimal("0.90"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=prov,
        statement_currency="SGD",
        caliber=ExtractionCaliber.HEADER_SUMMARY,
        page_numbers=(1, 2),
    )
    reconciled_res = StatementExtractionResult.create(
        producer_version="test-phase2c",
        source_content_digest="e" * 64,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="DBS",
        account_last4="1234",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
        balances=(StatementBalanceFact(currency="SGD", opening=Decimal("1000.00"), closing=Decimal("1900.00")),),
        transactions=(),
        positions=(),
        confidence=Decimal("0.88"),
        balance_validated=False,
        warnings=(),
        review_reasons=("Page 2 carry-forward mismatch of 100.00",),
        provenance=prov,
        statement_currency="SGD",
        caliber=ExtractionCaliber.RECONCILED,
        page_numbers=(1, 2),
    )
    await persist_caliber_observation_result(db, statement=stmt, result=header_res, source_trace_record_id=uuid4())
    await persist_statement_extraction_result(db, statement=stmt, result=reconciled_res, source_trace_record_id=uuid4())
    await db.commit()

    from tests.query_budget import capture_sql

    with capture_sql(db_engine, normalize=True) as review_sql:
        resp = await client.get(f"/statements/{stmt.id}/review")
    assert resp.status_code == status.HTTP_200_OK, resp.text
    result_record_queries = [q for q in review_sql if "FROM statement_extraction_results" in q]
    assert len(result_record_queries) == 1, result_record_queries
    body = resp.json()
    calibers = {obs["caliber"]: obs for obs in body["caliber_observations"]}
    assert {"header_summary", "reconciled"} <= set(calibers)
    assert calibers["header_summary"]["closing_balance"] == "2000.00"
    assert calibers["reconciled"]["page_numbers"] == [1, 2]
    assert body["caliber_reconciliation"]["agreed"] is False
    assert body["caliber_reconciliation"]["discrepancy_pages"] == [2]
