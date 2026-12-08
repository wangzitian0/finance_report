from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.extraction import BankStatementStatus, StatementSourceType
from src.extraction.orm.statement_summary import StatementSummary
from src.extraction.orm.reviewed_statement_envelope import StatementExtractionResultRecord
from src.ledger import AccountType
from src.pricing.orm.market_data import StockPrice
from src.reporting import ReportError
from src.routers import reports as reports_router
from src.schemas.streaming import ExportStreamEnvelope, ExportStreamMediaType
from tests.factories import seed_accounts_and_entry
from tests.reporting._report_fixtures import post_pair, seed_accounts, seed_fx_rates


@pytest.fixture
async def seeded_report_data(db: AsyncSession, test_user):
    res = await seed_accounts_and_entry(db, test_user.id, amount=Decimal("1000.00"), memo="Test Income")
    await db.commit()
    return res


@pytest.mark.parametrize(
    ("path", "extra_params", "expected_key", "expected_val"),
    [
        ("/reports/balance-sheet", {"currency": "SGD"}, "total_assets", "1000.00"),
        (
            "/reports/income-statement",
            {"start_date": date.today().isoformat(), "end_date": date.today().isoformat(), "currency": "SGD"},
            "total_income",
            "1000.00",
        ),
        (
            "/reports/cash-flow",
            {"start_date": date.today().isoformat(), "end_date": date.today().isoformat()},
            "summary",
            None,
        ),
    ],
)
async def test_core_report_endpoints(
    client, seeded_report_data, path: str, extra_params: dict, expected_key: str, expected_val: str | None
) -> None:
    resp = await client.get(path, params=extra_params)
    assert resp.status_code == 200 and expected_key in resp.json()
    if expected_val is not None:
        assert resp.json()[expected_key] == expected_val


async def test_AC5_16_1_balance_sheet_scope_and_export(client, monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[bool] = []
    fake = {
        "as_of_date": date(2026, 1, 31),
        "currency": "SGD",
        "assets": [],
        "liabilities": [],
        "equity": [],
        "total_assets": Decimal("0.00"),
        "total_liabilities": Decimal("0.00"),
        "total_equity": Decimal("0.00"),
        "net_income": Decimal("0.00"),
        "unrealized_fx_gain_loss": Decimal("0.00"),
        "net_worth_adjustment_gain_loss": Decimal("0.00"),
        "fx_warnings": [],
        "equation_delta": Decimal("0.00"),
        "is_balanced": True,
    }
    monkeypatch.setattr(reports_router, "generate_balance_sheet", lambda *_a, **kw: _rec_bs(received, kw, fake))
    for path, params in (
        ("/reports/balance-sheet", {"as_of_date": "2026-01-31", "currency": "SGD"}),
        ("/reports/balance-sheet", {"as_of_date": "2026-01-31", "currency": "SGD", "include_restricted": "false"}),
        (
            "/reports/exports",
            {
                "report_type": "balance-sheet",
                "format": "csv",
                "as_of_date": "2026-01-31",
                "currency": "SGD",
                "include_restricted": "true",
            },
        ),
    ):
        assert (await client.get(path, params=params)).status_code == 200
    assert received == [True, False, True]


async def _rec_bs(received: list[bool], kw: dict, fake: dict) -> dict:
    received.append(kw["include_restricted"])
    return fake


async def test_AC5_16_2_and_AC5_17_1_cash_flow_warnings_and_csv(client, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "start_date": date(2026, 1, 1),
        "end_date": date(2026, 1, 31),
        "currency": "SGD",
        "operating": [
            {
                "category": "operating",
                "subcategory": "Salary",
                "amount": Decimal("1000.00"),
                "description": "January salary",
            }
        ],
        "investing": [],
        "financing": [],
        "proof_state": "unproven",
        "proof_reasons": ["fx_rate_missing"],
        "summary": {
            "operating_activities": Decimal("1000.00"),
            "investing_activities": Decimal("0.00"),
            "financing_activities": Decimal("0.00"),
            "net_cash_flow": Decimal("1000.00"),
            "beginning_cash": Decimal("500.00"),
            "ending_cash": Decimal("1500.00"),
        },
        "fx_warnings": [
            {"type": "spot_rate_fallback", "from_currency": "USD", "to_currency": "SGD", "date": "2026-01-31"}
        ],
    }
    monkeypatch.setattr(reports_router, "generate_cash_flow", AsyncMock(return_value=payload))
    params = {"start_date": "2026-01-01", "end_date": "2026-01-31", "currency": "SGD"}
    resp = await client.get("/reports/cash-flow", params=params)
    assert resp.status_code == 200 and resp.json()["fx_warnings"] == payload["fx_warnings"]
    csv_resp = await client.get("/reports/exports", params={**params, "report_type": "cash-flow", "format": "csv"})
    assert (
        csv_resp.status_code == 200
        and "text/csv" in csv_resp.headers["content-type"]
        and "cash-flow-2026-01-01-to-2026-01-31.csv" in csv_resp.headers["content-disposition"]
    )
    assert (
        "Operating,Salary,1000.00,SGD,January salary" in csv_resp.text
        and "Net Cash Flow,,1000.00,SGD," in csv_resp.text
    )


async def test_net_worth_timeseries_endpoint_does_not_commit(
    client, db_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_ts(db: AsyncSession, *_a, **_kw):
        db.add(
            StockPrice(
                symbol="REPORT", price=Decimal("42.000000"), currency="USD", price_date=date(2026, 1, 31), source="test"
            )
        )
        await db.flush()
        return {"currency": "SGD", "granularity": "daily", "points": []}

    monkeypatch.setattr(reports_router, "get_net_worth_timeseries", fake_ts)
    resp = await client.get(
        "/reports/net-worth/timeseries",
        params={"from": "2026-01-01", "to": "2026-01-31", "granularity": "daily", "currency": "SGD"},
    )
    assert resp.status_code == 200 and resp.json()["points"] == []
    async with async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)() as session:
        assert (
            await session.scalar(
                select(StockPrice).where(StockPrice.symbol == "REPORT", StockPrice.price_date == date(2026, 1, 31))
            )
            is None
        )


async def test_AC17_14_2_net_worth_allocation_endpoint_returns_contract(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {
        "as_of_date": date(2026, 1, 31),
        "currency": "SGD",
        "include_restricted": True,
        "total_assets": Decimal("1500.00"),
        "total_liabilities": Decimal("500.00"),
        "net_worth": Decimal("1000.00"),
        "rows": [
            {
                "asset_class": "cash",
                "liquidity_class": "liquid",
                "source_currency": "SGD",
                "value": Decimal("1500.00"),
                "percentage_of_net_worth": Decimal("150.00"),
                "source_line_count": 1,
                "source_lines": [
                    {
                        "source_type": "ledger_account",
                        "source_id": None,
                        "label": "Main Bank",
                        "value": Decimal("1500.00"),
                    }
                ],
            },
            {
                "asset_class": "liability",
                "liquidity_class": "liability",
                "source_currency": "SGD",
                "value": Decimal("-500.00"),
                "percentage_of_net_worth": Decimal("-50.00"),
                "source_line_count": 1,
                "source_lines": [
                    {
                        "source_type": "ledger_account",
                        "source_id": None,
                        "label": "Credit Card",
                        "value": Decimal("-500.00"),
                    }
                ],
            },
        ],
    }
    monkeypatch.setattr(reports_router, "get_net_worth_allocation_schedule", AsyncMock(return_value=payload))
    resp = await client.get(
        "/reports/net-worth/allocation",
        params={"as_of_date": "2026-01-31", "currency": "SGD", "include_restricted": "true"},
    )
    assert resp.status_code == 200 and (
        resp.json()["net_worth"],
        resp.json()["rows"][0]["source_currency"],
        resp.json()["rows"][1]["value"],
    ) == ("1000.00", "SGD", "-500.00")


async def test_export_endpoint_envelope_and_csv_rows(client, seeded_report_data) -> None:
    resp_bs = await client.get(
        "/reports/exports", params={"report_type": "balance-sheet", "format": "csv", "currency": "SGD"}
    )
    assert resp_bs.status_code == 200 and "text/csv" in resp_bs.headers["content-type"]
    disp = resp_bs.headers["content-disposition"]
    assert (
        disp.startswith("attachment; filename=")
        and ExportStreamEnvelope(
            media_type=ExportStreamMediaType.CSV, filename=disp.split("filename=", 1)[1]
        ).to_headers()["Content-Disposition"]
        == disp
    )
    today = date.today().isoformat()
    assert (
        await client.get(
            "/reports/exports",
            params={
                "report_type": "income-statement",
                "format": "csv",
                "start_date": today,
                "end_date": today,
                "currency": "SGD",
            },
        )
    ).status_code == 200

    with patch(
        "src.routers.reports.generate_balance_sheet",
        new_callable=AsyncMock,
        return_value={
            "as_of_date": date(2026, 1, 31),
            "currency": "SGD",
            "assets": [{"name": "Cash", "amount": Decimal("100.00")}],
            "liabilities": [],
            "equity": [],
            "total_assets": Decimal("100.00"),
            "total_liabilities": Decimal("0.00"),
            "total_equity": Decimal("100.00"),
        },
    ):
        r1 = await client.get("/reports/exports", params={"report_type": "balance-sheet"})
        assert r1.status_code == 200 and "Cash,100.0" in r1.text and "Total Assets,,100.0" in r1.text
    with patch(
        "src.routers.reports.generate_income_statement",
        new_callable=AsyncMock,
        return_value={
            "start_date": date(2026, 1, 1),
            "end_date": date(2026, 1, 31),
            "currency": "SGD",
            "income": [{"name": "Sales", "amount": Decimal("200.00")}],
            "expenses": [],
            "total_income": Decimal("200.00"),
            "total_expenses": Decimal("0.00"),
            "net_income": Decimal("200.00"),
        },
    ):
        r2 = await client.get(
            "/reports/exports",
            params={"report_type": "income-statement", "start_date": "2026-01-01", "end_date": "2026-01-31"},
        )
        assert r2.status_code == 200 and "Sales,200.0" in r2.text and "Total Income,,200.0" in r2.text


@pytest.mark.parametrize(
    ("path", "attr", "params"),
    [
        ("/reports/balance-sheet", "generate_balance_sheet", {"currency": "SGD"}),
        (
            "/reports/income-statement",
            "generate_income_statement",
            {"start_date": date.today().isoformat(), "end_date": date.today().isoformat()},
        ),
        (
            "/reports/cash-flow",
            "generate_cash_flow",
            {"start_date": date.today().isoformat(), "end_date": date.today().isoformat()},
        ),
        ("/reports/exports", "generate_balance_sheet", {"report_type": "balance-sheet", "format": "csv"}),
    ],
)
async def test_reports_router_handles_report_error(
    client, monkeypatch: pytest.MonkeyPatch, path: str, attr: str, params: dict[str, str]
) -> None:
    monkeypatch.setattr(reports_router, attr, AsyncMock(side_effect=ReportError("boom")))
    resp = await client.get(path, params=params)
    assert resp.status_code == 400 and resp.json()["detail"] == "boom"


@pytest.mark.parametrize(
    ("params", "status_code", "detail"),
    [
        ({"report_type": "balance-sheet", "format": "json", "currency": "SGD"}, 422, None),
        ({"report_type": "unsupported", "format": "csv", "currency": "SGD"}, 422, None),
        (
            {"report_type": "income-statement", "format": "csv", "currency": "SGD"},
            400,
            "start_date and end_date are required",
        ),
        ({"report_type": "cash-flow", "format": "csv"}, 400, None),
    ],
)
async def test_export_report_validation_errors(client, params: dict, status_code: int, detail: str | None) -> None:
    resp = await client.get("/reports/exports", params=params)
    assert resp.status_code == status_code and (detail is None or detail in resp.json()["detail"])


async def test_get_currencies_requires_auth_and_uses_user_base_currency(
    client, public_client, db: AsyncSession, test_user
) -> None:
    assert (await public_client.get("/reports/currencies")).status_code == 401
    test_user.base_currency = "JPY"
    await db.commit()
    resp = await client.get("/reports/currencies")
    assert resp.status_code == 200
    assert resp.json()[0] == "JPY"


async def test_currencies_diagnostics_lineage_and_statement_custody_cash_flow(
    client, db: AsyncSession, test_user
) -> None:
    assert (await client.get("/reports/currencies")).json()[0] == "SGD"
    await seed_fx_rates(db, ("EUR", "GBP", "0.86", date(2024, 6, 1)), ("SGD", "USD", "0.74", date(2024, 6, 1)))
    assert {"SGD", "USD", "EUR", "GBP"} <= set((await client.get("/reports/currencies")).json())

    resp = await client.get("/reports/balance-sheet/diagnostics")
    assert resp.status_code == 200 and {"is_balanced", "equation_delta", "primary_category", "suggested_action"} <= set(
        resp.json()
    )
    with patch("src.routers.reports.run_balance_sheet_diagnostics", side_effect=ReportError("Diagnostics failure")):
        assert (await client.get("/reports/balance-sheet/diagnostics")).status_code == 400
    assert (await client.get(f"/reports/account-lineage?account_id={uuid4()}")).status_code == 404

    custody, income = await seed_accounts(
        db, test_user.id, ("DBS Multiplier", AccountType.ASSET), ("Bonus Income", AccountType.INCOME)
    )
    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=sha256(f"{test_user.id}:{custody.id}:2026-01".encode()).hexdigest(),
        institution="DBS",
        account_id=custody.id,
        currency="SGD",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("1500.00"),
        status=BankStatementStatus.APPROVED,
    )
    db.add(stmt)
    await db.flush()
    rec = StatementExtractionResultRecord(
        user_id=test_user.id,
        statement_id=stmt.id,
        content_digest=sha256(f"res:{stmt.id}".encode()).hexdigest(),
        source_content_digest=sha256(f"src:{stmt.id}".encode()).hexdigest(),
        schema_version="2",
        producer_version="test-2765",
        payload={"source_type": StatementSourceType.BANK.value, "period_start": "2026-01-01"},
        source_trace_record_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    db.add(rec)
    await db.flush()
    stmt.current_extraction_result_id = rec.id
    await post_pair(db, test_user.id, date(2026, 1, 15), "Multiplier Bonus", custody, income, "1500.00", commit=True)

    lin = await client.get(f"/reports/account-lineage?account_id={custody.id}&currency=SGD")
    assert lin.status_code == 200 and lin.json()["account_id"] == str(custody.id)
    params = {"start_date": "2026-01-01", "end_date": "2026-01-31", "currency": "SGD"}
    preview = (await client.get("/reports/cash-flow", params=params)).json()
    assert (
        preview["summary"]["operating_activities"],
        preview["summary"]["net_cash_flow"],
        preview["summary"]["ending_cash"],
    ) == ("1500.00", "1500.00", "1500.00")
    assert "cash_identity_compatibility_fallback" not in preview["proof_reasons"] and len(preview["operating"]) == 1
    events_page = (
        await client.get(
            "/reports/cash-flow/line-events", params={**params, "line_id": preview["operating"][0]["line_id"]}
        )
    ).json()
    assert (events_page["total"], events_page["events"][0]["memo"], events_page["events"][0]["amount"]) == (
        1,
        "Multiplier Bonus",
        "1500.00",
    )
    export_resp = await client.get("/reports/exports", params={**params, "report_type": "cash-flow", "format": "csv"})
    assert (
        export_resp.status_code == 200
        and "Operating,Bonus Income,1500.00,SGD,Inflow - Bonus Income" in export_resp.text
    )


async def test_credit_card_only_user_cash_flow_keeps_empty_custody_set(client, db: AsyncSession, test_user) -> None:
    """Liability-only approved statement yields empty cash custody set rather than None fallback."""
    card, dining = await seed_accounts(
        db, test_user.id, ("Liberty Card", AccountType.LIABILITY), ("Dining Expense", AccountType.EXPENSE)
    )
    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=sha256(f"{test_user.id}:{card.id}:2026-02".encode()).hexdigest(),
        institution="Liberty Card",
        account_id=card.id,
        currency="SGD",
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        opening_balance=Decimal("0.00"),
        closing_balance=Decimal("-200.00"),
        status=BankStatementStatus.APPROVED,
    )
    db.add(stmt)
    await db.flush()
    rec = StatementExtractionResultRecord(
        user_id=test_user.id,
        statement_id=stmt.id,
        content_digest=sha256(f"cc-res:{stmt.id}".encode()).hexdigest(),
        source_content_digest=sha256(f"cc-src:{stmt.id}".encode()).hexdigest(),
        schema_version="2",
        producer_version="test-3253",
        payload={"source_type": StatementSourceType.BANK.value, "period_start": "2026-02-01"},
        source_trace_record_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    db.add(rec)
    await db.flush()
    stmt.current_extraction_result_id = rec.id
    await post_pair(db, test_user.id, date(2026, 2, 10), "Dining charge", dining, card, "200.00", commit=False)
    manual_bank, salary = await seed_accounts(
        db, test_user.id, ("Unbound Cash", AccountType.ASSET), ("Side Income", AccountType.INCOME)
    )
    await post_pair(
        db, test_user.id, date(2026, 2, 12), "Manual cash entry", manual_bank, salary, "500.00", commit=True
    )

    resp = await client.get(
        "/reports/cash-flow",
        params={"start_date": "2026-02-01", "end_date": "2026-02-28", "currency": "SGD"},
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["ending_cash"] == "0.00"
    assert payload["summary"]["net_cash_flow"] == "0.00"
    assert "cash_identity_missing" in payload["proof_reasons"]


async def test_credit_card_with_processing_repayment_is_proven_across_cash_flow_and_package(
    client, db: AsyncSession, test_user
) -> None:
    """Liability card + 1199 Processing repayment with zero non-system cash assets ties at 0.00 and proven."""
    from src.audit import SqlTraceRecordRepository, TraceEmitter
    from src.audit.money import Money
    from src.extraction import (
        ExtractedTransactionFact,
        ExtractionMethod,
        SourceProvenance,
        StatementBalanceFact,
        StatementEvidenceType,
        StatementExtractionResult,
        extraction_trace_policy_registry,
        persist_statement_extraction_result,
    )
    from src.extraction.extension.extraction_trace import build_extraction_trace_records
    from src.ledger import Entry, ProcessingAccount, account_service, post_entry

    proc_cfg = ProcessingAccount()
    card, dining, proc = await seed_accounts(
        db,
        test_user.id,
        ("Citi SG Card", AccountType.LIABILITY),
        ("Dining Expense", AccountType.EXPENSE),
        ("Processing", AccountType.ASSET, "SGD", {"code": proc_cfg.code, "is_system": True}),
    )
    digest = sha256(f"{test_user.id}:{card.id}:2025-04".encode()).hexdigest()
    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=digest,
        institution="Citi SG Card",
        account_id=card.id,
        currency="SGD",
        period_start=date(2025, 4, 1),
        period_end=date(2025, 4, 30),
        opening_balance=Decimal("-1200.00"),
        closing_balance=Decimal("-650.00"),
        status=BankStatementStatus.APPROVED,
    )
    db.add(stmt)
    await db.flush()
    res = StatementExtractionResult.create(
        producer_version="test@1",
        source_content_digest=digest,
        source_type=StatementSourceType.BANK,
        evidence_type=StatementEvidenceType.TRANSACTION_LEDGER,
        institution="Citi SG Card",
        account_last4="7890",
        statement_currency="SGD",
        period_start=date(2025, 4, 1),
        period_end=date(2025, 4, 30),
        balances=(StatementBalanceFact("SGD", Decimal("-1200.00"), Decimal("-650.00")),),
        transactions=(
            ExtractedTransactionFact(
                fact_id="citi-1",
                transaction_date=date(2025, 4, 4),
                description="DIN TAI FUNG",
                amount=Decimal("145.00"),
                direction="OUT",
                currency="SGD",
                balance_after=Decimal("-1345.00"),
                confidence=Decimal("0.95"),
            ),
            ExtractedTransactionFact(
                fact_id="citi-2",
                transaction_date=date(2025, 4, 11),
                description="MARIBANK REPAYMENT",
                amount=Decimal("1200.00"),
                direction="IN",
                currency="SGD",
                balance_after=Decimal("-145.00"),
                confidence=Decimal("0.95"),
            ),
        ),
        positions=(),
        confidence=Decimal("0.95"),
        balance_validated=True,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf", method=ExtractionMethod.DETERMINISTIC, provider="test", model="test@1"
        ),
    )
    traces = build_extraction_trace_records(
        res, user_id=test_user.id, execution_id=f"test:{stmt.id}:res", occurred_at=datetime.now(UTC)
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
    await persist_statement_extraction_result(
        db, statement=stmt, result=res, source_trace_record_id=traces[0].record_id
    )
    await post_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2025, 4, 4),
        memo="DIN TAI FUNG",
        entry=Entry.transfer(debit=dining.id, credit=card.id, money=Money(Decimal("145.00"), "SGD")),
        base_currency="SGD",
    )
    await post_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2025, 4, 11),
        memo="MARIBANK REPAYMENT",
        entry=Entry.transfer(debit=card.id, credit=proc.id, money=Money(Decimal("1200.00"), "SGD")),
        base_currency="SGD",
    )
    await db.commit()

    cf_resp = await client.get(
        "/reports/cash-flow",
        params={"start_date": "2025-04-01", "end_date": "2025-04-30", "currency": "SGD"},
    )
    assert cf_resp.status_code == 200, cf_resp.text
    cf = cf_resp.json()
    assert cf["summary"]["ending_cash"] == "0.00"
    assert cf["summary"]["net_cash_flow"] == "0.00"
    assert cf["cash_bridge"]["unclassified_cash"] == "0.00"
    assert cf["proof_state"] == "proven"
    assert cf["proof_reasons"] == []

    pkg_resp = await client.get(
        "/reports/package",
        params={
            "framework_id": "personal_us_gaap_like",
            "start_date": "2025-04-01",
            "end_date": "2025-04-30",
            "as_of_date": "2025-04-30",
            "currency": "SGD",
        },
    )
    assert pkg_resp.status_code == 200, pkg_resp.text
    pkg = pkg_resp.json()
    assert pkg["sections"]["cash_flow"]["summary"]["ending_cash"] == "0.00"
    assert pkg["sections"]["cash_flow"]["proof_state"] == "proven"
    blocker_codes = {b["code"] for b in pkg["readiness"]["blockers"]}
    assert "cash_identity_missing" not in blocker_codes
    assert "cash_balance_input_missing" not in blocker_codes


async def test_cash_flow_opening_gap_months_3198_lists_missing_intermediate_months(
    client, db: AsyncSession, test_user
) -> None:
    """3198 cross-period gap plug surfaces missing intermediate YYYY-MM months and omits when adjacent."""
    from src.audit.money import Money
    from src.ledger import Direction, Entry, account_service, initialize_opening_positions, submit_system_journal_entry

    bank, gap_equity = await seed_accounts(
        db,
        test_user.id,
        ("Gap Bank", AccountType.ASSET),
        ("Unexplained Gap", AccountType.EQUITY, "SGD", {"code": "3198", "is_system": True}),
    )
    stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=sha256(f"{test_user.id}:{bank.id}:gap".encode()).hexdigest(),
        institution="Gap Bank",
        account_id=bank.id,
        currency="SGD",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 3, 31),
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("600.00"),
        status=BankStatementStatus.APPROVED,
    )
    db.add(stmt)
    await db.flush()
    rec = StatementExtractionResultRecord(
        user_id=test_user.id,
        statement_id=stmt.id,
        content_digest=sha256(f"gap-res:{stmt.id}".encode()).hexdigest(),
        source_content_digest=sha256(f"gap-src:{stmt.id}".encode()).hexdigest(),
        schema_version="2",
        producer_version="test-2977",
        payload={"source_type": StatementSourceType.BANK.value, "period_start": "2025-01-01"},
        source_trace_record_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    db.add(rec)
    await db.flush()
    stmt.current_extraction_result_id = rec.id
    await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2025, 1, 1),
        balances={bank.id: Decimal("100.00")},
        currency="SGD",
        base_currency="SGD",
    )
    await submit_system_journal_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2025, 3, 1),
        memo="Unexplained statement gap adjustment (2025-01-31 to 2025-03-01)",
        lines_data=[
            {
                "account_id": bank.id,
                "direction": Direction.DEBIT,
                "amount": Decimal("500.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2025-01-31", "gap_end": "2025-03-01"},
            },
            {
                "account_id": gap_equity.id,
                "direction": Direction.CREDIT,
                "amount": Decimal("500.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2025-01-31", "gap_end": "2025-03-01"},
            },
        ],
        base_currency="SGD",
        operation="cross-period-gap",
    )
    await submit_system_journal_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2025, 2, 1),
        memo="Adjacent plug no missing month",
        lines_data=[
            {
                "account_id": bank.id,
                "direction": Direction.DEBIT,
                "amount": Decimal("10.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2025-01-31", "gap_end": "2025-02-01"},
            },
            {
                "account_id": gap_equity.id,
                "direction": Direction.CREDIT,
                "amount": Decimal("10.00"),
                "currency": "SGD",
                "event_type": account_service.CROSS_PERIOD_GAP_PLUG_EVENT_TYPE,
                "tags": {"gap_start": "2025-01-31", "gap_end": "2025-02-01"},
            },
        ],
        base_currency="SGD",
        operation="cross-period-gap-adjacent",
    )
    await db.commit()

    adj = await client.get(
        "/reports/cash-flow",
        params={"start_date": "2025-01-01", "end_date": "2025-02-15", "currency": "SGD"},
    )
    assert adj.status_code == 200, adj.text
    assert "opening_gap_months" not in adj.json()["cash_bridge"]

    gap = await client.get(
        "/reports/cash-flow",
        params={"start_date": "2025-01-01", "end_date": "2025-03-31", "currency": "SGD"},
    )
    assert gap.status_code == 200, gap.text
    assert gap.json()["cash_bridge"]["opening_gap_months"] == ["2025-02"]


async def test_reports_package_policy_decisions_endpoint_returns_paginated_decisions(
    client, seeded_report_data
) -> None:
    resp = await client.get(
        "/reports/package/policy-decisions",
        params={
            "framework_id": "personal_us_gaap_like",
            "start_date": date.today().isoformat(),
            "end_date": date.today().isoformat(),
            "as_of_date": date.today().isoformat(),
            "limit": 10,
            "offset": 0,
        },
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert isinstance(payload["decisions"], list)
    assert payload["limit"] == 10 and payload["offset"] == 0
    assert payload["total"] == len(payload["decisions"])
    assert payload["total"] >= 0


async def test_get_data_quality_health_endpoint_success_and_params(client, seeded_report_data) -> None:
    resp = await client.get("/reports/data-quality")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data["score"], int) and data["score"] > 0
    assert data["grade"] in {"A_AUDIT_READY", "B_BALANCED_GAPS", "C_ATTENTION_NEEDED"}
    assert {
        "as_of_date",
        "currency",
        "temporal_continuity_invariant",
        "reconciliation_purity_invariant",
        "lineage_anchors_invariant",
    } <= data.keys()
    assert (
        data["equation_invariant"]["is_healthy"] is True
        and isinstance(data["timeline"], list)
        and len(data["timeline"]) == 12
        and isinstance(data["action_items"], list)
    )

    custom = await client.get("/reports/data-quality?as_of_date=2026-06-30&currency=USD")
    assert custom.status_code == 200 and (
        custom.json()["as_of_date"],
        custom.json()["currency"],
    ) == ("2026-06-30", "USD")


@patch("src.routers.reports.compute_personal_data_quality")
async def test_get_data_quality_health_report_error_returns_400(mock_compute: AsyncMock, client, db, test_user) -> None:
    mock_compute.side_effect = ReportError("Exchange rate unavailable for SGD/JPY")
    resp = await client.get("/reports/data-quality")
    assert resp.status_code == 400 and "Exchange rate unavailable" in resp.text
