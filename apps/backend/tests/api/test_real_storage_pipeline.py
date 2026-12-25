from __future__ import annotations
from decimal import Decimal
from pathlib import Path
import pytest
from httpx import AsyncClient
from moto import mock_aws
from src.config import settings
from src.extraction import (
    BankStatementStatus,
    RunActorKind,
    RunKind,
    RunTrigger,
    list_runs,
    resolve_statement_transactions,
)
from src.extraction.orm.statement_summary import StatementSummary
from src.extraction.extension import statement_pipeline
from src.runtime import StorageService

REPO_ROOT = Path(__file__).resolve().parents[4]
CSV_FIXTURE = REPO_ROOT / "tests" / "e2e" / "fixtures" / "vision_hard_gate_statement.csv"
EXPECTED_TRANSACTION_COUNT = 6
EXPECTED_TOTAL_INCOME = Decimal("5600.00")
EXPECTED_TOTAL_EXPENSES = Decimal("5600.00")


@pytest.fixture(scope="module", autouse=True)
def _aws_mock():
    with mock_aws():
        yield


@pytest.fixture
def real_s3(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "s3_endpoint", None)
    monkeypatch.setattr(settings, "s3_access_key", "testing")
    monkeypatch.setattr(settings, "s3_secret_key", "testing")
    monkeypatch.setattr(settings, "s3_bucket", "real-pipeline-test")
    monkeypatch.setattr(settings, "ai_api_key", "test-placeholder-key")
    monkeypatch.setattr(settings, "ai_base_url", "http://127.0.0.1:9/unroutable")
    StorageService._checked_buckets.clear()
    yield
    StorageService._checked_buckets.clear()


async def _upload_csv(client: AsyncClient) -> dict:
    resp = await client.post(
        "/statements",
        files={"file": ("vision_hard_gate_statement.csv", CSV_FIXTURE.read_bytes(), "text/csv")},
        data={"institution": "Generic Vision Hard Gate"},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


async def test_upload_parses_through_real_storage_round_trip(real_s3, client: AsyncClient, db):
    result = await _upload_csv(client)
    await statement_pipeline.wait_for_parse_tasks()
    db.expire_all()
    statement = await db.get(StatementSummary, result["id"])
    assert statement is not None
    # The file proves itself, so it is in the books without a click.
    assert statement.status == BankStatementStatus.APPROVED, statement.validation_error
    key = f"statements/{result['id']}/{statement.file_hash[:16]}.csv"
    stored = StorageService().get_object(key)
    assert stored == CSV_FIXTURE.read_bytes()
    txns = await resolve_statement_transactions(db, statement)
    assert len(txns) == EXPECTED_TRANSACTION_COUNT
    gross = sum((abs(Decimal(str(t.amount))) for t in txns), Decimal("0"))
    assert gross == EXPECTED_TOTAL_INCOME + EXPECTED_TOTAL_EXPENSES


async def test_retry_loads_source_back_through_real_storage(real_s3, client: AsyncClient, db, test_user):
    user_id = test_user.id
    result = await _upload_csv(client)
    await statement_pipeline.wait_for_parse_tasks()
    # A statement in the books is read again only after a person takes it out. It then waits for them.
    rejected = await client.post(f"/statements/{result['id']}/rejections", json={})
    assert rejected.status_code == 200, rejected.text
    await statement_pipeline.wait_for_parse_tasks()
    earlier_runs = await list_runs(db, result["id"], user_id)
    retry_resp = await client.post(f"/statements/{result['id']}/runs", json={})
    assert retry_resp.status_code == 202, retry_resp.text
    retried = retry_resp.json()
    await statement_pipeline.wait_for_parse_tasks()
    db.expire_all()
    statement = await db.get(StatementSummary, result["id"])
    assert statement is not None
    assert retried["state"] is not None
    assert (retried["kind"], retried["actor_kind"], retried["trigger"]) == (
        RunKind.EXTRACT.value,
        RunActorKind.USER.value,
        RunTrigger.RERUN.value,
    )
    assert (
        earlier_runs
        and retried["parent_run_id"] == str(earlier_runs[-1].id)
        and retried["seq"] == earlier_runs[-1].seq + 1
    )
    assert statement.status == BankStatementStatus.APPROVED, statement.validation_error
    assert (await client.post(f"/statements/{result['id']}/rejections", json={})).status_code == 200
    await statement_pipeline.wait_for_parse_tasks()
    key = f"statements/{result['id']}/{statement.file_hash[:16]}.csv"
    StorageService().delete_object(key)
    err_resp = await client.post(f"/statements/{result['id']}/runs", json={})
    assert err_resp.status_code == 503, err_resp.text
    await statement_pipeline.wait_for_parse_tasks()
    db.expire_all()
    refreshed = await db.get(StatementSummary, result["id"])
    assert refreshed is not None
    assert refreshed.status == BankStatementStatus.APPROVED, (
        "deleting source storage object should fail fast with 503 without corrupting the booked file"
    )
