import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import SqlTraceRecordRepository, TraceEmitter
from src.book import settle_accounts
from src.extraction import (
    BankStatementStatus,
    DocumentType,
    ExtractedPositionFact,
    ExtractionMethod,
    SourceProvenance,
    StatementEvidenceType,
    StatementExtractionResult,
    StatementSourceType,
    TransactionDirection,
    extraction_trace_policy_registry,
    parse_brokerage_csv_payload,
)
from src.extraction.extension.brokerage_positions import (
    _asset_type,
    _clean_decimal,
    _parse_date,
    _payload_currency,
    _statement_date,
    detect_broker,
    parse_brokerage_positions,
)
from src.extraction.extension.extraction_trace import build_extraction_trace_records
from src.extraction.extension.reviewed_statement_envelope import persist_statement_extraction_result
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AssetType, AtomicPosition, AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.portfolio import PositionService
from src.portfolio.orm.portfolio import ManagedPosition


async def _seed_statement(
    db,
    user_id,
    *,
    file_hash,
    file_path,
    original_filename,
    institution="Moomoo",
    status=BankStatementStatus.PARSED,
    currency="SGD",
    extraction_metadata=None,
    transactions=None,
    **summary_kwargs,
) -> StatementSummary:
    doc = UploadedDocument(
        user_id=user_id,
        file_path=file_path,
        file_hash=file_hash,
        original_filename=original_filename,
        document_type=DocumentType.BANK_STATEMENT,
        extraction_metadata=extraction_metadata,
    )
    db.add(doc)
    await db.flush()
    stmt = StatementSummary(
        user_id=user_id,
        uploaded_document_id=doc.id,
        file_hash=file_hash,
        institution=institution,
        currency=currency,
        status=status,
        extraction_metadata=extraction_metadata,
        **summary_kwargs,
    )
    db.add(stmt)
    await db.flush()
    db.add_all(
        [
            AtomicTransaction(
                user_id=user_id,
                txn_date=t["txn_date"],
                description=t["description"],
                amount=t["amount"],
                direction=t["direction"],
                reference=t.get("reference"),
                currency=t.get("currency", currency),
                dedup_hash=uuid4().hex + uuid4().hex,
                source_documents=[{"doc_id": str(doc.id), "doc_type": DocumentType.BANK_STATEMENT.value}],
            )
            for t in transactions or []
        ]
    )
    await db.flush()
    return stmt


def test_detect_broker_and_value_coercion_helpers():
    assert (
        detect_broker(filename="moomoo-2504.pdf", institution=None, text=""),
        detect_broker(filename="statement.pdf", institution="Futu Securities", text=""),
        detect_broker(filename="activity.csv", institution=None, text="Interactive Brokers LLC"),
        _clean_decimal(None),
        _clean_decimal("N/A"),
        _clean_decimal("1,234.56"),
        _clean_decimal(Decimal("7.89")),
        _clean_decimal("not-a-number"),
        _parse_date(None),
        _parse_date("UNKNOWN"),
        _parse_date("2026-05").isoformat(),
        _parse_date("2026/05/18").isoformat(),
        _parse_date("bad-date"),
        _payload_currency({}, default="sgd"),
        _statement_date({"snapshot_date": "2026-06-01"}).isoformat(),
        _asset_type("fund"),
        _asset_type("money_market"),
        _asset_type("equity"),
        _asset_type("etf"),
        _asset_type("unsupported"),
    ) == (
        "Moomoo",
        "Futu",
        "Interactive Brokers",
        None,
        None,
        Decimal("1234.56"),
        Decimal("7.89"),
        None,
        None,
        None,
        "2026-05-31",
        "2026-05-18",
        None,
        "SGD",
        "2026-06-01",
        AssetType.MUTUAL_FUND,
        AssetType.MUTUAL_FUND,
        AssetType.STOCK,
        AssetType.ETF,
        None,
    )


@pytest.mark.parametrize(
    ("filename", "payload", "expected"),
    [
        (
            "activity.csv",
            {
                "statement": {
                    "institution": "Interactive Brokers",
                    "period_end": "2026-05",
                    "currency": "usd",
                    "holdings": [
                        {"symbol": "BROKEN", "quantity": "N/A", "market_value": "100.00"},
                        {
                            "isin": "SG9999000001",
                            "quantity": "1,234.5",
                            "marketValue": "9,876.54",
                            "asset_class": "money_market",
                            "sector": "Cash",
                            "geography": "SG",
                        },
                    ],
                }
            },
            (
                "Interactive Brokers",
                "SG9999000001",
                "2026-05-31",
                Decimal("1234.5"),
                Decimal("9876.54"),
                "USD",
                AssetType.MUTUAL_FUND,
                "Cash",
                "SG",
            ),
        ),
        (
            "ibkr.csv",
            {
                "institution": "Interactive Brokers",
                "snapshot_date": "2026-06-01",
                "currency": "USD",
                "securities": [
                    {
                        "ticker": "VWRA",
                        "broker": "IBKR UK",
                        "snapshot_date": "2026-06-02",
                        "position": "3",
                        "value": "360.123",
                        "asset_type": "etf",
                        "currency": "usd",
                    }
                ],
            },
            ("IBKR UK", "VWRA", "2026-06-02", Decimal("3"), Decimal("360.12"), "USD", AssetType.ETF, None, None),
        ),
    ],
)
def test_parse_brokerage_positions_valid_cases(filename, payload, expected):
    snaps = parse_brokerage_positions(payload, filename=filename)
    assert len(snaps) == 1
    s = snaps[0]
    assert (
        s.broker,
        s.asset_identifier,
        s.snapshot_date.isoformat(),
        s.quantity,
        s.market_value,
        s.currency,
        s.asset_type,
        s.sector,
        s.geography,
    ) == expected


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        (
            "futu-2506.pdf",
            {
                "institution": "Futu",
                "statement": {"period_end": "2025-06-30", "currency": "HKD"},
                "events": [{"description": "Stock and options valuation", "amount": "100.00"}],
            },
        ),
        (
            "futu.pdf",
            {
                "statement": {"period_end": "2026-05-18", "currency": "HKD"},
                "events": [
                    "not a dict",
                    {"description": "Cash balance", "amount": "9999.00"},
                    {"description": "Stock valuation", "amount": "UNKNOWN"},
                    {"description": "Stock valuation", "amount": "100.00"},
                    {"description": "Stock valuation", "amount": "-1.41"},
                    {"description": "Stock and options value", "amount": "250.00"},
                ],
            },
        ),
        (
            "moomoo.pdf",
            {
                "statement": {"period_end": "2026-05-18", "currency": "SGD"},
                "events": [
                    "not a dict",
                    {"description": "Money Market Fund rebate", "amount": "UNKNOWN"},
                    {"description": "Money Market Fund redemption", "amount": "-10.00"},
                    {"description": "Money Market Fund dividend", "amount": "25.00"},
                    {"description": "Money Market Fund transfer", "amount": "100.00", "direction": "OUT"},
                    {"raw_text": "Subscription 0001 Bad Quantity Fund SGD 2026/05/18 settled 1.0000 UNKNOWN 1250.50"},
                    {"raw_text": "Subscription 0001 Zero Value Fund SGD 2026/05/18 settled 1.0000 10.00 0.00"},
                    {"raw_text": "Subscription 0001 Zero Quantity Fund SGD 2026/05/18 settled 1.0000 0.00 10.00"},
                    {"description": "Cash transfer", "amount": "100.00"},
                ],
            },
        ),
        (
            "futu.pdf",
            {
                "statement": {"period_end": "2026-05-18", "currency": "HKD"},
                "events": [{"description": "Cash balance", "amount": "999.00"}],
            },
        ),
        ("unknown.pdf", {"positions": [{"symbol": "BAD", "quantity": "UNKNOWN", "market_value": None}]}),
        (
            "futu.pdf",
            {
                "statement": {"period_end": "2026-05-18", "currency": "SGD"},
                "events": [
                    {"description": "Platform fee", "amount": "-1.41"},
                    {"description": "Platform fee", "amount": "1.41", "direction": "OUT"},
                    {"description": "Securities transfer", "amount": "100.00", "direction": "OUT"},
                    {"description": "Dividend income", "amount": "50.00", "direction": "IN"},
                    {"description": "腾讯控股 股息", "amount": "120.00", "direction": "IN"},
                    {"description": "Brokerage cash interest", "amount": "5.11", "direction": "IN"},
                    {"description": "Stock valuation", "amount": "0.00"},
                    {"description": "Stock valuation", "amount": "-1.41"},
                ],
            },
        ),
    ],
)
def test_parse_brokerage_positions_ignores_non_position_events(filename, payload):
    assert parse_brokerage_positions(payload, filename=filename) == []


async def test_broker_account_currency_and_normalization(db, test_user):
    db.add(
        AtomicPosition(
            user_id=test_user.id,
            snapshot_date=date(2026, 5, 18),
            asset_identifier="01810",
            broker="Futu",
            quantity=Decimal("100"),
            market_value=Decimal("5500.00"),
            currency="HKD",
            dedup_hash="futu-hkd-account-currency",
            source_documents={},
        )
    )
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)
    pos_svc = PositionService()
    lower = await pos_svc._get_or_create_broker_account(db, test_user.id, "Lower Broker", "hkd ")
    blank = await pos_svc._get_or_create_broker_account(db, test_user.id, "Blank Broker", "   ")
    await db.commit()
    futu_acct = (
        await db.execute(
            select(Account).where(
                Account.user_id == test_user.id, Account.type == AccountType.ASSET, Account.name == "Futu"
            )
        )
    ).scalar_one()
    assert (futu_acct.currency, lower.currency, blank.currency) == ("HKD", "HKD", "USD")


def test_extraction_2661_1_positions_csv_with_date_column_is_read():
    headers = ["Symbol", "Quantity", "Market Value", "Currency", "As-Of Date"]
    rows = [
        {"Symbol": "AAPL", "Quantity": "10", "Market Value": "1900.25", "Currency": "USD", "As-Of Date": "2026-05-15"},
        {"Symbol": "MSFT", "Quantity": "5", "Market Value": "2150.00", "Currency": "USD", "As-Of Date": "2026-05-18"},
    ]
    payload = parse_brokerage_csv_payload(headers, rows, institution="Interactive Brokers", filename="positions.csv")
    snapshots = parse_brokerage_positions(payload, filename="positions.csv", institution="Interactive Brokers")
    assert (
        payload["period_start"],
        payload["period_end"],
        payload["snapshot_date"],
        payload["statement"]["period_end"],
        [p["snapshot_date"] for p in payload["positions"]],
        len(snapshots),
    ) == ("2026-05-15", "2026-05-18", "2026-05-18", "2026-05-18", ["2026-05-15", "2026-05-18"], 2)


def test_brokerage_positions_keep_cost_basis_and_unit_cost_and_treat_na_as_none():
    """#2920: Statement-stated cost_basis and unit_cost persist on AtomicPosition while N/A stays None."""
    headers = ["Symbol", "Quantity", "Market Value", "Cost Basis", "Unit Cost", "Currency", "As-Of Date"]
    rows = [
        {
            "Symbol": "VTI",
            "Quantity": "10",
            "Market Value": "2800.00",
            "Cost Basis": "2500.00",
            "Unit Cost": "250.000000",
            "Currency": "USD",
            "As-Of Date": "2026-05-18",
        },
        {
            "Symbol": "SPAXX",
            "Quantity": "500",
            "Market Value": "500.00",
            "Cost Basis": "N/A",
            "Unit Cost": "--",
            "Currency": "USD",
            "As-Of Date": "2026-05-18",
        },
    ]
    payload = parse_brokerage_csv_payload(headers, rows, institution="Fidelity", filename="fidelity.csv")
    read = {
        pos.asset_identifier: pos
        for pos in parse_brokerage_positions(payload, filename="fidelity.csv", institution="Fidelity")
    }
    assert (read["VTI"].cost_basis, read["VTI"].unit_cost) == (Decimal("2500.00"), Decimal("250.000000"))
    assert (read["SPAXX"].cost_basis, read["SPAXX"].unit_cost) == (None, None)


async def _approve(client, statement_id) -> None:
    review = (await client.get(f"/statements/{statement_id}/review")).json()
    approved = await client.post(
        f"/statements/{statement_id}/approvals",
        json={"expected_source_result_digest": review["source_result_digest"], "create_account_if_missing": True},
    )
    assert approved.status_code == 200, approved.text


async def test_brokerage_cash_vs_securities_custody_separation_and_retire_reject_cleanup(
    client, db: AsyncSession, test_user
) -> None:
    """#2962: Custody codes exclude securities from cash flow, and retire/reject clean the holdings of a file."""
    from src.composition import compose_statement_posting_dependencies
    from src.extraction import RetireStatementCommand
    from src.extraction.extension.source_lifecycle import retire_statement
    from src.extraction.extension.statement_posting import create_statement_account_from_confirmation
    from src.extraction.extension.statement_workflow import reject_statement_workflow
    from src.ledger import NON_CASH_ASSET_CODES, cash_custody_account_ids_subquery
    from src.ledger.extension.reporting_reads import list_cash_eligible_asset_account_ids
    from src.portfolio import InvestmentAccountingService, TradeAccounts, TradeOrder
    from src.reporting.extension.cash_flow import _select_cash_account_ids

    for code in ("1210", "1300", "1310", "AUTO-ASSET"):
        assert code in NON_CASH_ASSET_CODES

    sec_acct = Account(user_id=test_user.id, name="Moomoo", code="AUTO-ASSET", type=AccountType.ASSET, currency="SGD")
    cash_acct = Account(
        user_id=test_user.id, name="Moomoo Cash", code="AUTO-BANK", type=AccountType.ASSET, currency="SGD"
    )
    inv_1210 = Account(user_id=test_user.id, name="Broker 1210", code="1210", type=AccountType.ASSET, currency="SGD")
    db.add_all([sec_acct, cash_acct, inv_1210])
    await db.flush()

    eligible_ids = await list_cash_eligible_asset_account_ids(db, test_user.id)
    subq_ids = set((await db.execute(cash_custody_account_ids_subquery(test_user.id))).scalars().all())
    cf_ids, _ = _select_cash_account_ids([sec_acct, cash_acct, inv_1210], None)
    assert eligible_ids == {cash_acct.id}
    assert subq_ids == {cash_acct.id}
    assert sec_acct.id not in cf_ids and inv_1210.id not in cf_ids and cash_acct.id in cf_ids

    # Mixed brokerage statement initially linked to AUTO-ASSET must route cash confirmation to AUTO-BANK
    mixed_stmt = StatementSummary(
        user_id=test_user.id,
        file_hash=f"mixed-{uuid4().hex[:12]}",
        institution="Moomoo",
        account_last4="9988",
        currency="SGD",
        status=BankStatementStatus.PARSED,
        account_id=sec_acct.id,
    )
    db.add(mixed_stmt)
    await db.flush()
    confirmed_cash_acct = await create_statement_account_from_confirmation(
        db, mixed_stmt, test_user.id, settle_accounts=settle_accounts
    )
    assert confirmed_cash_acct.id != sec_acct.id and confirmed_cash_acct.code == "AUTO-BANK"

    # DELETE/retire cleans AtomicPosition & orphaned snapshot-only ManagedPosition
    stmt_del = await _seed_statement(
        db,
        test_user.id,
        file_hash=f"del-clean-{uuid4().hex[:8]}",
        file_path="statements/ibkr/del.pdf",
        original_filename="ibkr-del.pdf",
        account_last4="3344",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
        opening_balance=None,
        closing_balance=None,
        balance_validated=False,
        extraction_metadata={"is_brokerage": True},
        transactions=[],
    )
    ext_del = StatementExtractionResult.create(
        producer_version="extractor@cleanup-test",
        source_content_digest="c" * 64,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
        statement_currency="SGD",
        institution="Interactive Brokers",
        account_last4="3344",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
        balances=(),
        transactions=(),
        positions=(
            ExtractedPositionFact(
                fact_id="ibkr-snap-only",
                symbol="CSPX",
                quantity=Decimal("5"),
                market_value=Decimal("2500.00"),
                currency="SGD",
                confidence=Decimal("0.96"),
                asset_type="etf",
            ),
        ),
        confidence=Decimal("0.96"),
        balance_validated=None,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.GOLDEN_FIXTURE,
            provider="fixture-provider",
            model="fixture-model-v1",
        ),
    )
    traces = build_extraction_trace_records(
        ext_del,
        user_id=test_user.id,
        execution_id=f"clean-del:{stmt_del.id}",
        occurred_at=datetime.now(UTC),
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces)
    await persist_statement_extraction_result(
        db, statement=stmt_del, result=ext_del, source_trace_record_id=traces[0].record_id
    )
    await db.commit()

    await _approve(client, stmt_del.id)
    assert await db.scalar(select(AtomicPosition.quantity).where(AtomicPosition.asset_identifier == "CSPX")) == 5

    await retire_statement(
        db,
        RetireStatementCommand(statement_id=stmt_del.id, user_id=test_user.id),
        dependencies=compose_statement_posting_dependencies(),
    )
    assert (
        await db.scalars(
            select(AtomicPosition).where(
                AtomicPosition.user_id == test_user.id, AtomicPosition.asset_identifier == "CSPX"
            )
        )
    ).all() == []
    assert (
        await db.scalars(
            select(ManagedPosition).where(
                ManagedPosition.user_id == test_user.id, ManagedPosition.asset_identifier == "CSPX"
            )
        )
    ).all() == []

    # Reject cleans AtomicPosition while preserving a trade-backed ManagedPosition and recomputing from trades
    stmt_rej = await _seed_statement(
        db,
        test_user.id,
        file_hash=f"rej-trade-{uuid4().hex[:8]}",
        file_path="statements/moomoo/rej.pdf",
        original_filename="moomoo-rej.pdf",
        account_last4="5566",
        period_start=date(2026, 7, 1),
        period_end=date(2026, 7, 31),
        opening_balance=None,
        closing_balance=None,
        balance_validated=False,
        extraction_metadata={"is_brokerage": True},
        transactions=[],
    )
    ext_rej = StatementExtractionResult.create(
        producer_version="extractor@cleanup-test",
        source_content_digest="d" * 64,
        source_type=StatementSourceType.BROKERAGE,
        evidence_type=StatementEvidenceType.POSITION_SNAPSHOT,
        statement_currency="SGD",
        institution="Moomoo",
        account_last4="5566",
        period_start=date(2026, 7, 1),
        period_end=date(2026, 7, 31),
        balances=(),
        transactions=(),
        positions=(
            ExtractedPositionFact(
                fact_id="moomoo-snap-trade",
                symbol="QQQ",
                quantity=Decimal("10"),
                market_value=Decimal("4000.00"),
                currency="SGD",
                confidence=Decimal("0.96"),
                asset_type="etf",
            ),
        ),
        confidence=Decimal("0.96"),
        balance_validated=None,
        warnings=(),
        review_reasons=(),
        provenance=SourceProvenance(
            intake_mode="pdf",
            method=ExtractionMethod.GOLDEN_FIXTURE,
            provider="fixture-provider",
            model="fixture-model-v1",
        ),
    )
    traces_rej = build_extraction_trace_records(
        ext_rej,
        user_id=test_user.id,
        execution_id=f"clean-rej:{stmt_rej.id}",
        occurred_at=datetime.now(UTC),
    )
    await TraceEmitter(SqlTraceRecordRepository(db, extraction_trace_policy_registry())).emit_many(traces_rej)
    await persist_statement_extraction_result(
        db, statement=stmt_rej, result=ext_rej, source_trace_record_id=traces_rej[0].record_id
    )
    await db.flush()
    await InvestmentAccountingService().post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=date(2026, 7, 10),
            asset_identifier="QQQ",
            quantity=Decimal("3"),
            unit_price=Decimal("350.00"),
            currency="SGD",
        ),
        accounts=TradeAccounts(cash=cash_acct.id, investment=sec_acct.id),
    )
    await db.commit()

    await _approve(client, stmt_rej.id)
    assert await db.scalar(select(AtomicPosition.quantity).where(AtomicPosition.asset_identifier == "QQQ")) == 10
    await reject_statement_workflow(
        db,
        statement_id=stmt_rej.id,
        user_id=test_user.id,
        dependencies=compose_statement_posting_dependencies(),
    )
    assert (
        await db.scalars(
            select(AtomicPosition).where(
                AtomicPosition.user_id == test_user.id, AtomicPosition.asset_identifier == "QQQ"
            )
        )
    ).all() == []
    qqq_pos = await db.scalar(
        select(ManagedPosition).where(
            ManagedPosition.user_id == test_user.id, ManagedPosition.asset_identifier == "QQQ"
        )
    )
    assert qqq_pos is not None and qqq_pos.quantity == Decimal("3.000000") and qqq_pos.cost_basis == Decimal("1050.00")
