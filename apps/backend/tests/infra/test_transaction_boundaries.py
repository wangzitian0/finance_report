from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import src.orm_registry  # noqa: F401
from src.pricing.extension import market_data
from src.pricing.orm.market_data import FxRate, StockPrice

PROJECT_ROOT = Path(__file__).resolve().parents[4]
SRC_ROOT = PROJECT_ROOT / "apps" / "backend" / "src"
ALLOWED_COMMIT_BOUNDARIES = frozenset(
    {
        ("extraction/extension/statement_parsing.py", "handle_parse_failure"),
        ("extraction/extension/statement_parsing.py", "_claim_statement_ingestion_phase"),
        ("extraction/extension/statement_parsing.py", "_persist_statement_ingestion_phase"),
        ("extraction/extension/statement_parsing.py", "StatementIngestionUseCase._end_failed_attempt"),
        ("extraction/extension/statement_parsing.py", "_execute_statement_ingestion._flush_diagnostics"),
        ("extraction/extension/statement_parsing_supervisor.py", "reap_stale_parsing_runs"),
        ("extraction/extension/statement_parsing_supervisor.py", "parsing_heartbeat.beat"),
        ("extraction/extension/statement_workflow.py", "approve_statement_workflow"),
        ("extraction/extension/statement_workflow.py", "analyze_tenant_tables"),
        ("extraction/extension/statement_classification_run.py", "execute_classify_run"),
        ("extraction/extension/statement_classification_run.py", "_classify_in_phases"),
        ("extraction/extension/statement_classification_run.py", "_write_batch"),
        ("extraction/extension/statement_classification_run.py", "_finish"),
        ("extraction/extension/statement_classification_run.py", "_fail"),
        ("extraction/extension/statement_classification_run.py", "_approve_and_finish"),
        ("pricing/extension/scheduler.py", "run_daily_market_data_sync"),
        ("pricing/extension/ingest.py", "make_statement_price_handler._handle"),
    }
)


def _scanned_domain_src_files() -> list[Path]:
    return sorted(
        p
        for p in SRC_ROOT.rglob("*.py")
        if p.relative_to(SRC_ROOT).parts[0] not in {"routers", "schemas"} and p.name != "database.py"
    )


def _commit_calls(files: list[Path]) -> list[tuple[str, str, int]]:
    calls: list[tuple[str, str, int]] = []

    def walk(node: ast.AST, fn: str, stack: tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            stack = (*stack, node.name)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "commit":
            calls.append((fn, ".".join(stack), node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, fn, stack)

    for p in files:
        walk(ast.parse(p.read_text(), filename=str(p)), p.relative_to(SRC_ROOT).as_posix(), ())
    return calls


@pytest.mark.no_db
def test_service_commit_calls_are_documented_boundary_exceptions() -> None:
    calls = _commit_calls(_scanned_domain_src_files())
    unexpected = [f"{fn}:{ln} in {qn}" for fn, qn, ln in calls if (fn, qn) not in ALLOWED_COMMIT_BOUNDARIES]
    stale = sorted(ALLOWED_COMMIT_BOUNDARIES - {(fn, qn) for fn, qn, _ in calls})
    assert unexpected == [], f"Unexpected service .commit() calls: {unexpected}"
    assert stale == [], f"Stale ALLOWED_COMMIT_BOUNDARIES entries: {stale}"


@pytest.mark.no_db
def test_no_on_commit_callback_smuggling_in_backend_src() -> None:
    offenders: list[str] = []
    for p in sorted(SRC_ROOT.rglob("*.py")):
        rel = p.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(p.read_text(), filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arg_names = [a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)]
                if "on_commit" in arg_names:
                    offenders.append(f"{rel}:{node.lineno} declares on_commit")
            elif isinstance(node, ast.Call):
                if any(kw.arg == "on_commit" for kw in node.keywords):
                    offenders.append(f"{rel}:{node.lineno} passes on_commit")
    assert offenders == [], f"Forbidden on_commit callback smuggling: {offenders}"


async def test_market_data_fx_persistence_is_rollbackable_and_router_commits(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    rate = await market_data._persist_fx_rate(
        db,
        market_data.FxRateObservation(
            base_currency="USD",
            quote_currency="SGD",
            rate=Decimal("1.350000"),
            rate_date=date(2026, 1, 5),
            source="test",
        ),
    )
    await db.rollback()
    assert (
        rate == Decimal("1.350000")
        and await db.scalar(
            select(FxRate).where(
                FxRate.base_currency == "USD", FxRate.quote_currency == "SGD", FxRate.rate_date == date(2026, 1, 5)
            )
        )
        is None
    )

    monkeypatch.setattr(
        market_data._providers,
        "_fetch_validated_fx_rate_series",
        lambda *_a: _async_ret(
            market_data.ValidatedMarketObservationSeries(
                observations=[
                    market_data.FxRateObservation(
                        base_currency="USD",
                        quote_currency="SGD",
                        rate=Decimal("1.350000"),
                        rate_date=date(2026, 1, 5),
                        source="test",
                    )
                ],
                provider_success=True,
            )
        ),
    )
    monkeypatch.setattr(
        market_data._providers,
        "_fetch_validated_stock_price_series",
        lambda *_a: _async_ret(
            market_data.ValidatedMarketObservationSeries(
                observations=[
                    market_data.StockPriceObservation(
                        symbol="AAPL",
                        price=Decimal("190.250000"),
                        currency="USD",
                        price_date=date(2026, 1, 5),
                        source="test",
                    )
                ],
                provider_success=True,
            )
        ),
    )
    fx_resp, stock_resp = (
        await client.post(
            "/pricing/fx/syncs", json={"pairs": ["USD/SGD"], "start_date": "2026-01-05", "end_date": "2026-01-05"}
        ),
        await client.post(
            "/pricing/stocks/syncs", json={"symbols": ["AAPL"], "start_date": "2026-01-05", "end_date": "2026-01-05"}
        ),
    )
    assert (fx_resp.status_code, fx_resp.json()["inserted"], stock_resp.status_code, stock_resp.json()["inserted"]) == (
        200,
        1,
        200,
        1,
    )
    assert (
        await db.scalar(
            select(FxRate).where(
                FxRate.base_currency == "USD", FxRate.quote_currency == "SGD", FxRate.rate_date == date(2026, 1, 5)
            )
        )
        is not None
    )
    assert (
        await db.scalar(
            select(StockPrice).where(StockPrice.symbol == "AAPL", StockPrice.price_date == date(2026, 1, 5))
        )
        is not None
    )


async def _async_ret(val):
    return val


async def test_external_io_inside_open_app_transaction_raises_and_ingestion_passes(
    db: AsyncSession,
    db_engine,
    test_user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    import hashlib
    from uuid import uuid4

    import httpx
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from src.composition import compose_statement_ingestion_use_case
    from src.database import get_session_maker
    from src.extraction import BankStatementStatus
    from src.extraction.orm.statement_summary import StatementSummary
    from src.extraction.base.types import ParseJob, StatementIngestionStatus
    from src.extraction.base.validation import split_multi_account_extraction
    from src.extraction.extension.service import ExtractionService
    from src.runtime.extension.storage import StorageService
    from tests._support.guards import UnexpectedExternalIO, acknowledge_violations
    from tests.conftest import active_guarded_app_transactions
    from tests.extraction._statement_run_helpers import create_test_run

    maker = get_session_maker()
    async with maker() as open_session:
        await open_session.execute(text("SELECT 1"))
        with pytest.raises(
            UnexpectedExternalIO, match="External I/O attempted while an application AsyncSession transaction is open"
        ):
            StorageService("test-bucket")._run_s3(lambda: b"", log_msg="probe", err_msg="err")
        async with httpx.AsyncClient() as http_client:
            with pytest.raises(
                UnexpectedExternalIO,
                match="External I/O attempted while an application AsyncSession transaction is open",
            ):
                await http_client.get("https://example.com/")
        await open_session.rollback()
    assert len(acknowledge_violations()) == 2

    pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    file_hash = hashlib.sha256(pdf_bytes).hexdigest()
    stmt = StatementSummary(
        id=uuid4(),
        user_id=test_user.id,
        file_hash=file_hash,
        institution="DBS",
        status=BankStatementStatus.PARSING,
    )
    db.add(stmt)
    await db.commit()
    run = await create_test_run(db, stmt)
    await db.commit()

    observed_txns: dict[str, int] = {}

    async def fake_content_loader(_storage_key: str) -> bytes:
        observed_txns["content_loader"] = active_guarded_app_transactions()
        return pdf_bytes

    async def fake_extract_vision(self, *_args, **_kwargs):
        observed_txns["vision"] = active_guarded_app_transactions()
        return (
            split_multi_account_extraction(
                {
                    "institution": "DBS",
                    "currency": "SGD",
                    "period_start": "2026-01-01",
                    "period_end": "2026-01-31",
                    "opening_balance": "100.00",
                    "closing_balance": "100.00",
                    "transactions": [],
                }
            ),
            None,
        )

    monkeypatch.setattr(ExtractionService, "_extract_vision_source", fake_extract_vision)
    worker_maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    use_case = replace(
        compose_statement_ingestion_use_case(session_maker=worker_maker),
        content_loader=fake_content_loader,
        extraction_service_factory=ExtractionService,
    )
    outcome = await use_case.execute(
        ParseJob(
            statement_id=stmt.id,
            run_id=run.id,
            user_id=test_user.id,
            account_id=None,
            storage_key="statements/test/doc.pdf",
            filename="doc.pdf",
            file_hash=file_hash,
            institution="DBS",
        ),
        content=None,
    )

    assert outcome.status is StatementIngestionStatus.COMPLETED
    assert observed_txns == {"content_loader": 0, "vision": 0}


async def test_statement_upload_and_rerun_close_db_transaction_before_pipeline_dispatch(
    client, db, test_user, monkeypatch
) -> None:
    """Statement upload, rerun, and classify dispatch with no open app transaction and issue no post-dispatch SQL."""
    from uuid import UUID

    from src.config import settings
    from src.extraction import BankStatementStatus, claim_run, finish_run
    from src.extraction.orm.statement_summary import StatementSummary
    from src.extraction.orm.statement_run import StatementRun
    from src.routers import statements as statements_router
    from tests.conftest import active_guarded_app_transactions
    from tests.query_budget import capture_sql

    for attr, val in (
        ("s3_endpoint", None),
        ("s3_access_key", "testing"),
        ("s3_secret_key", "testing"),
        ("s3_bucket", "tx-boundary-test"),
    ):
        monkeypatch.setattr(settings, attr, val)

    class FakeStorage:
        def upload_bytes(self, *_args, **_kwargs) -> None:
            return None

        def get_object(self, *_args, **_kwargs) -> bytes:
            return b"date,description,amount,direction\n2026-01-02,Salary,100.00,IN\n"

    monkeypatch.setattr(statements_router, "StorageService", lambda: FakeStorage())
    dispatched: list[tuple[str, int]] = []
    request_stmts: list[str] = []
    sql_counts_at_dispatch: list[int] = []

    async def spy_parse_pipeline(*, job, content, db):
        dispatched.append(("parse", active_guarded_app_transactions(task_scoped=True, inherited=True)))
        sql_counts_at_dispatch.append(len(request_stmts))
        return None

    async def spy_classify_run(run_id, *, db):
        dispatched.append(("classify", active_guarded_app_transactions(task_scoped=True, inherited=True)))
        sql_counts_at_dispatch.append(len(request_stmts))
        return None

    monkeypatch.setattr(statements_router, "submit_parse_pipeline", spy_parse_pipeline)
    monkeypatch.setattr(statements_router, "submit_classify_run", spy_classify_run)

    csv_bytes = b"date,description,amount,direction\n2026-01-02,Salary,100.00,IN\n"
    with capture_sql(db) as active_sql:
        request_stmts = active_sql
        upload_resp = await client.post(
            "/statements",
            files={"file": ("tx-boundary.csv", csv_bytes, "text/csv")},
            data={"institution": "DBS"},
        )
    assert upload_resp.status_code == 202, upload_resp.text
    assert len(sql_counts_at_dispatch) == 1 and len(request_stmts) == sql_counts_at_dispatch[0] > 0

    stmt_id = UUID(upload_resp.json()["id"])
    stmt = await db.get(StatementSummary, stmt_id)
    assert stmt is not None
    stmt.status = BankStatementStatus.PARSED
    upload_run = (await db.execute(select(StatementRun).where(StatementRun.statement_id == stmt_id))).scalar_one()
    assert upload_run.user_id == test_user.id
    await claim_run(db, upload_run.id)
    await finish_run(db, upload_run.id)
    await db.commit()

    with capture_sql(db) as active_sql:
        request_stmts = active_sql
        rerun_resp = await client.post(f"/statements/{stmt_id}/runs", json={})
    assert rerun_resp.status_code == 202, rerun_resp.text
    assert len(sql_counts_at_dispatch) == 2 and len(request_stmts) == sql_counts_at_dispatch[1] > 0

    rerun_id = UUID(rerun_resp.json()["id"])
    await claim_run(db, rerun_id)
    await finish_run(db, rerun_id)
    await db.refresh(stmt)
    assert stmt.status is BankStatementStatus.PARSING
    stmt.status = BankStatementStatus.PARSED
    await db.commit()

    with capture_sql(db) as active_sql:
        request_stmts = active_sql
        classify_resp = await client.post(f"/statements/{stmt_id}/runs", json={"kind": "classify"})
    assert classify_resp.status_code == 202, classify_resp.text
    assert len(sql_counts_at_dispatch) == 3 and len(request_stmts) == sql_counts_at_dispatch[2] > 0
    assert dispatched == [("parse", 0), ("parse", 0), ("classify", 0)]
