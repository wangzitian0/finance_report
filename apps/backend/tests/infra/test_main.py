from __future__ import annotations

import asyncio
import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request
from httpx import AsyncClient


async def test_health_healthy_and_degraded_failures(
    client: AsyncClient, public_client: AsyncClient, monkeypatch
) -> None:
    from infra2_sdk.service import ProbeResult
    from src.boot import Bootloader
    from src.database import get_db
    from src.main import app

    monkeypatch.setattr(
        Bootloader, "_check_s3", AsyncMock(return_value=ProbeResult(name="object_storage", ok=True, detail="Reachable"))
    )
    ok = await client.get("/health")
    d = ok.json()
    assert (
        ok.status_code == 200
        and {"status", "timestamp", "checks"} <= set(d)
        and (d["status"], d["checks"]["database"]["ok"], d["checks"]["object_storage"]["ok"]) == ("healthy", True, True)
    )

    async def bad_db():
        s = MagicMock()
        s.execute.side_effect = Exception("DB Down")
        yield s

    app.dependency_overrides[get_db] = bad_db
    try:
        r_db = await public_client.get("/health")
    finally:
        app.dependency_overrides.clear()
    assert (r_db.status_code, r_db.json()["status"], r_db.json()["checks"]["database"]["ok"]) == (
        200,
        "degraded",
        False,
    )

    monkeypatch.setattr(
        Bootloader,
        "_check_s3",
        AsyncMock(return_value=ProbeResult(name="object_storage", ok=False, detail="Bucket missing")),
    )
    r_s3 = await public_client.get("/health")
    assert (r_s3.status_code, r_s3.json()["status"], r_s3.json()["checks"]["object_storage"]["ok"]) == (
        200,
        "degraded",
        False,
    )
    assert r_s3.json()["checks"]["object_storage"]["detail"] in {"failed", "timeout"}


async def test_health_advisory_3p_blips_report_degraded_without_503(monkeypatch) -> None:
    from unittest.mock import patch

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from infra2_sdk.config import EnvironmentManifest
    from infra2_sdk.service import ProbeResult, init_service
    from src import main as main_module
    from src.boot import Bootloader
    from src.config import Settings, build_env_manifest

    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setattr(main_module.settings, "environment", "staging", raising=False)
    monkeypatch.setattr(
        Bootloader, "_check_database", AsyncMock(return_value=ProbeResult(name="database", ok=True, detail="OK"))
    )
    monkeypatch.setattr(
        Bootloader, "_check_s3", AsyncMock(return_value=ProbeResult(name="object_storage", ok=True, detail="OK"))
    )
    monkeypatch.setattr(
        Bootloader, "_check_cache", AsyncMock(return_value=ProbeResult(name="cache", ok=True, detail="OK"))
    )
    monkeypatch.setattr(
        Bootloader,
        "_check_workflow_engine",
        AsyncMock(return_value=ProbeResult(name="workflow_engine", ok=True, detail="OK")),
    )
    monkeypatch.setattr(
        Bootloader, "_check_telemetry", AsyncMock(return_value=ProbeResult(name="telemetry", ok=True, detail="OK"))
    )
    monkeypatch.setattr(main_module.settings, "ai_api_key", "", raising=False)
    monkeypatch.setattr(main_module.settings, "openpanel_client_id", "", raising=False)
    monkeypatch.setattr(main_module.settings, "market_data_yahoo_timeout_seconds", 0, raising=False)

    test_app = FastAPI()
    manifest = build_env_manifest()
    init_service(
        test_app,
        "finance-report-backend",
        checks=main_module._build_health_checks(),
        manifest=manifest,
        health_extra=main_module._health_extra,
        cache_seconds=0.0,
    )
    with patch(
        "src.runtime.extension.adapters.create_async_http_client",
        side_effect=AssertionError("outbound HTTP probe forbidden on /health"),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as c:
            resp = await c.get("/health")
    payload = resp.json()
    assert resp.status_code == 200
    assert payload["status"] == "healthy"
    assert payload["advisory_status"] == "degraded"
    for dep in ("market_data", "analytics", "llm"):
        assert payload["advisory_checks"][dep]["ok"] is False
        assert payload["advisory_checks"][dep]["status"] == "absent"
        assert payload["advisory_checks"][dep]["required"] is False
        assert payload["advisory_checks"][dep]["detail"] == "failed"
    for dep in ("database", "object_storage", "cache", "workflow_engine", "telemetry"):
        assert payload["checks"][dep]["ok"] is True

    monkeypatch.setattr(main_module.settings, "ai_api_key", "test-key", raising=False)
    monkeypatch.setattr(main_module.settings, "ai_base_url", "https://ai.example/v1", raising=False)
    monkeypatch.setattr(main_module.settings, "openpanel_api_url", "https://op.example/api", raising=False)
    monkeypatch.setattr(main_module.settings, "openpanel_client_id", "cid", raising=False)
    monkeypatch.setattr(main_module.settings, "market_data_yahoo_timeout_seconds", 5, raising=False)
    with patch(
        "src.runtime.extension.adapters.create_async_http_client",
        side_effect=AssertionError("outbound HTTP probe forbidden on /health"),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as c:
            healthy_resp = await c.get("/health")
    healthy_payload = healthy_resp.json()
    assert healthy_resp.status_code == 200
    assert healthy_payload["advisory_status"] == "healthy"
    for dep in ("market_data", "analytics", "llm"):
        assert healthy_payload["advisory_checks"][dep]["ok"] is True
        assert healthy_payload["advisory_checks"][dep]["status"] == "present"
        assert healthy_payload["advisory_checks"][dep]["detail"] == "ok"


async def test_statement_routes_smoke_and_contracts(client: AsyncClient, monkeypatch) -> None:
    from src import main as main_module
    from src.config import DEFAULT_LLM_ROLE_MODELS, Settings
    from src.database import Base, get_db
    from src.extraction import BankStatementStatus
    from src.extraction.orm.layer1 import UploadedDocument
    from src.extraction.orm.layer2 import AtomicTransaction
    from src.extraction.orm.statement_summary import StatementSummary
    from src.observability import ErrorIds
    from src.schemas.extraction import StatementDecisionRequest

    assert (await client.get("/statements/00000000-0000-0000-0000-000000000000")).status_code == 404
    pending = await client.get("/statements/pending-review")
    assert pending.status_code == 200 and (pending.json()["items"], pending.json()["total"]) == ([], 0)
    assert (await client.post("/statements", data={"institution": "DBS"})).status_code == 422

    assert StatementDecisionRequest().notes is None and StatementDecisionRequest(notes="x").notes == "x"
    assert (
        BankStatementStatus.UPLOADED.value,
        BankStatementStatus.PARSED.value,
        BankStatementStatus.APPROVED.value,
    ) == ("uploaded", "parsed", "approved")
    assert Base.metadata is not None and inspect.isasyncgenfunction(get_db)
    assert (StatementSummary.__tablename__, AtomicTransaction.__tablename__, UploadedDocument.__tablename__) == (
        "statement_summaries",
        "atomic_transactions",
        "uploaded_documents",
    )
    assert all(hasattr(StatementSummary, a) for a in ("uploaded_document_id", "file_hash", "status")) and all(
        hasattr(AtomicTransaction, a) for a in ("dedup_hash", "source_documents", "balance_after")
    )

    for key in ("S3_BUCKET", "LLM_LARGE_MODEL", "LLM_SMALL_MODEL", "LLM_MULTIMODAL_MODEL"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert (s.ai_provider, s.s3_bucket, s.large_model, s.small_model, s.multimodal_model) == (
        "zai",
        "statements",
        DEFAULT_LLM_ROLE_MODELS["large_model"],
        DEFAULT_LLM_ROLE_MODELS["small_model"],
        DEFAULT_LLM_ROLE_MODELS["multimodal_model"],
    )
    assert "postgresql" in Settings().database_url or "sqlite" in Settings().database_url

    import json

    mock_logger = MagicMock()
    monkeypatch.setattr(main_module, "logger", mock_logger)
    req = MagicMock(spec=Request, state=MagicMock(request_id="req-123"))
    resp = await main_module.global_exception_handler(req, RuntimeError("boom"))
    body = json.loads(bytes(resp.body))
    assert (resp.status_code, body["request_id"], mock_logger.exception.call_args.kwargs.get("error_id")) == (
        500,
        "req-123",
        ErrorIds.UNHANDLED_EXCEPTION,
    )


async def test_lifespan_starts_and_stops_all_background_jobs_and_run_once(monkeypatch) -> None:
    import asyncio
    from src import main as main_module
    from src.boot import Bootloader
    from src.runtime import BACKGROUND_JOBS

    started: list[str] = []
    cancelled: list[str] = []

    def _make_fake_loop(job_name: str):
        async def _loop(stop_event: asyncio.Event) -> None:
            started.append(job_name)
            try:
                await stop_event.wait()
            except asyncio.CancelledError:
                cancelled.append(job_name)
                raise

        return _loop

    in_process_jobs = [job for job in BACKGROUND_JOBS if job.scheduler == "in_process"]
    monkeypatch.setattr(Bootloader, "validate", AsyncMock())
    monkeypatch.setattr(
        main_module,
        "BACKGROUND_JOB_LOOPS",
        {job.name: _make_fake_loop(job.name) for job in in_process_jobs},
    )

    async with main_module.lifespan(main_module.app):
        await asyncio.sleep(0.01)
        assert sorted(started) == sorted(job.name for job in in_process_jobs)

    assert sorted(cancelled) == sorted(job.name for job in in_process_jobs)

    once_calls: list[str] = []

    async def _fake_once() -> dict[str, int]:
        once_calls.append("outbox-drain")
        return {"published": 2}

    monkeypatch.setitem(main_module.BACKGROUND_JOB_ONCE, "outbox_relay", _fake_once)
    res = await main_module.run_background_job_once("outbox-drain")
    assert (once_calls, res) == (["outbox-drain"], {"job": "outbox_relay", "cli_name": "outbox-drain", "published": 2})

    with pytest.raises(ValueError, match="Unknown background job"):
        await main_module.run_background_job_once("no-such-job")


async def test_background_job_once_handlers_execute_real_wrappers(db_engine, monkeypatch) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src import main as main_module

    recorded_failures: list[str] = []
    monkeypatch.setattr(main_module, "reap_stale_parsing_runs", AsyncMock(return_value=4))
    monkeypatch.setattr(main_module, "run_daily_market_data_sync", AsyncMock())
    monkeypatch.setattr(main_module, "sweep_orphaned_storage_objects", AsyncMock(return_value=2))
    monkeypatch.setattr(
        main_module,
        "record_market_data_sync_failure",
        lambda *, reason: recorded_failures.append(reason),
    )

    maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(main_module, "async_session_maker", maker)

    assert await main_module.run_background_job_once("parsing-reap") == {
        "job": "parsing_supervisor",
        "cli_name": "parsing-reap",
        "reaped": 4,
    }
    assert await main_module.run_background_job_once("market-data-sync") == {
        "job": "market_data_scheduler",
        "cli_name": "market-data-sync",
        "completed": 1,
    }
    assert await main_module.run_background_job_once("storage-sweep") == {
        "job": "storage_sweep",
        "cli_name": "storage-sweep",
        "deleted": 2,
    }
    assert await main_module.run_background_job_once("outbox-drain") == {
        "job": "outbox_relay",
        "cli_name": "outbox-drain",
        "published": 0,
    }

    monkeypatch.setattr(main_module, "run_daily_market_data_sync", AsyncMock(side_effect=RuntimeError("sync boom")))
    with pytest.raises(RuntimeError, match="sync boom"):
        await main_module.run_background_job_once("market-data-sync")
    assert recorded_failures == ["RuntimeError"]


async def test_global_exception_handler_maps_transient_pg_lock_and_timeout_to_503(monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    from fastapi import Request
    from sqlalchemy.exc import DBAPIError

    from src import main as main_module

    mock_logger = MagicMock()
    monkeypatch.setattr(main_module, "logger", mock_logger)
    req = MagicMock(spec=Request, state=MagicMock(request_id="req-lock-1"))

    for sqlstate in ("55P03", "57014"):
        exc = DBAPIError("SELECT 1", {}, SimpleNamespace(sqlstate=sqlstate))
        resp = await main_module.global_exception_handler(req, exc)
        body = json.loads(bytes(resp.body))
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "2"
        assert body["error_id"] == "database_busy"
        assert body["request_id"] == "req-lock-1"
    assert mock_logger.warning.call_count == 2
    mock_logger.exception.assert_not_called()


async def test_health_checks_keep_their_bound_while_the_request_loop_is_busy(monkeypatch) -> None:
    """A check of many round trips answers in time while requests hold the event loop between them."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from infra2_sdk.service import ProbeResult, init_service
    from src import main as main_module
    from src.boot import Bootloader

    def answers(name: str, round_trips: int):
        async def check() -> ProbeResult:
            for _ in range(round_trips):
                await asyncio.sleep(0.001)
            return ProbeResult(name=name, ok=True, detail="OK")

        return check

    monkeypatch.setattr(main_module.settings, "environment", "staging", raising=False)
    monkeypatch.setattr(main_module, "get_test_session_maker", lambda: None)
    for method, name in (
        ("_check_database", "database"),
        ("_check_s3", "object_storage"),
        ("_check_cache", "cache"),
        ("_check_telemetry", "telemetry"),
    ):
        monkeypatch.setattr(Bootloader, method, answers(name, 1))
    # The Staging workflow check: TCP, health, CSRF and worker query, each with several turns of its loop.
    monkeypatch.setattr(Bootloader, "_check_workflow_engine", answers("workflow_engine", 20))
    test_app = FastAPI()
    init_service(
        test_app,
        "finance-report-backend",
        checks=main_module._build_health_checks(),
        check_timeout_seconds=1.0,
        cache_seconds=0.0,
    )
    stop = asyncio.Event()

    async def requests() -> None:
        while not stop.is_set():
            time.sleep(0.1)  # the synchronous work of one request between two of its awaits
            await asyncio.sleep(0)

    load = asyncio.create_task(requests())
    try:
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
            payload = (await client.get("/health")).json()
    finally:
        stop.set()
        await load

    assert {name: check["detail"] for name, check in payload["checks"].items()} == dict.fromkeys(
        ("cache", "database", "object_storage", "telemetry", "workflow_engine"), "ok"
    )


async def test_health_database_check_does_not_wait_for_the_default_executor(monkeypatch) -> None:
    """Password hashing, S3 reads and PDF rendering share that executor. A full one is not a database fault."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from infra2_sdk.service import ProbeResult, init_service
    from src import main as main_module
    from src.boot import Bootloader

    async def ok() -> ProbeResult:
        return ProbeResult(name="database", ok=True, detail="OK")

    monkeypatch.setattr(main_module, "get_test_session_maker", lambda: None)
    monkeypatch.setattr(Bootloader, "_check_database", ok)
    test_app = FastAPI()
    init_service(
        test_app,
        "finance-report-backend",
        checks={"database": main_module._check_database_probe},
        check_timeout_seconds=1.0,
        cache_seconds=0.0,
    )
    loop = asyncio.get_running_loop()
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(loop, "_default_executor", executor)
        busy = loop.run_in_executor(None, release.wait)
        try:
            async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
                payload = (await client.get("/health")).json()
        finally:
            release.set()
            await busy

    assert payload["checks"]["database"]["detail"] == "ok"


async def test_health_check_cancels_a_call_that_does_not_answer(monkeypatch) -> None:
    from src import main as main_module
    from src.boot import Bootloader

    async def never() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(Bootloader, "_check_cache", never)
    monkeypatch.setattr(main_module, "HEALTH_CHECK_TIMEOUT_SECONDS", 0.05)

    with pytest.raises(TimeoutError):
        await asyncio.to_thread(main_module._boot_probe("_check_cache"))


async def test_lifespan_loads_the_workflow_client_before_the_first_request(monkeypatch) -> None:
    from src import main as main_module

    loader = MagicMock()
    monkeypatch.setattr(main_module, "importlib", loader)
    monkeypatch.setattr(main_module.Bootloader, "validate", AsyncMock(return_value=True))
    monkeypatch.setattr(main_module, "load_model_client", AsyncMock())
    monkeypatch.setattr(main_module, "BACKGROUND_JOBS", ())

    async with main_module.lifespan(main_module.app):
        loader.import_module.assert_called_once_with("prefect.client.orchestration")
