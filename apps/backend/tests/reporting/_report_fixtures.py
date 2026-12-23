from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.config import settings
from src.reconciliation import RuleType
from src.reconciliation.extension import transaction_classification
from src.reconciliation.extension.transaction_classification import CategoryProposal, TransactionCategory
from src.reconciliation.orm.classification import ClassificationRule
from src.ledger import (
    AccountNature,
    AccountType,
    Direction,
    JournalEntryStatus,
    initialize_opening_positions,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.pricing import ManualValuationComponentType, ManualValuationLiquidityClass
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.pricing.orm.market_data import FxRate, StockPrice
from src.reporting import PERSONAL_REPORT_PACKAGE_CONTRACT, PERSONAL_REPORT_PACKAGE_NOTES
from src.schemas import (
    PersonalReportingFrameworkId,
    PersonalReportPackageContractResponse,
    PersonalReportPackageDocument,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageNotesResponse,
)
from tests._support.portfolio_fixtures import _make_atomic_position, _make_managed_position
from tests._support.statement_fixtures import ingest_reviewed_bank_statement as _ingest_reviewed_bank_statement
from tests.query_budget import capture_sql

STANDARD_CHART_SPEC: tuple[tuple[str, AccountType], ...] = (
    ("Cash", AccountType.ASSET),
    ("Credit Card", AccountType.LIABILITY),
    ("Owner Equity", AccountType.EQUITY),
    ("Salary", AccountType.INCOME),
    ("Dining", AccountType.EXPENSE),
)


async def seed_accounts(
    db: AsyncSession,
    user_id: UUID,
    *specs: tuple[Any, ...],
    currency: str = "SGD",
    commit: bool = False,
) -> list[Account]:
    accounts = []
    for spec in specs:
        name, acct_type = spec[0], spec[1]
        acct_ccy = spec[2] if len(spec) > 2 else currency
        extra = spec[3] if len(spec) > 3 else {}
        accounts.append(Account(user_id=user_id, name=name, type=acct_type, currency=acct_ccy, **extra))
    db.add_all(accounts)
    if commit:
        await db.commit()
        for account in accounts:
            await db.refresh(account)
    else:
        await db.flush()
    return accounts


async def build_standard_chart_of_accounts(db: AsyncSession, user_id: UUID, *, currency: str = "SGD") -> list[Account]:
    return await seed_accounts(db, user_id, *STANDARD_CHART_SPEC, currency=currency, commit=True)


def make_entry(
    user_id: UUID,
    entry_date: date,
    memo: str,
    lines: list[tuple[Any, ...]],
    *,
    status: JournalEntryStatus = JournalEntryStatus.POSTED,
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    tags: dict[str, Any] | None = None,
    event_type: str | None = None,
) -> JournalEntry:
    entry = JournalEntry(user_id=user_id, entry_date=entry_date, memo=memo, source_type=source_type, status=status)
    entry.lines = [
        JournalLine(
            account_id=item[0].id,
            direction=item[1],
            amount=Decimal(str(item[2])),
            currency=item[3] if len(item) > 3 else item[0].currency or "SGD",
            fx_rate=item[4] if len(item) > 4 else None,
            tags=tags,
            event_type=item[5] if len(item) > 5 else event_type,
        )
        for item in lines
    ]
    return entry


def make_pair_entry(
    user_id: UUID,
    entry_date: date,
    memo: str,
    debit_account: Account,
    credit_account: Account,
    amount: Decimal | str,
    *,
    currency: str = "SGD",
    fx_rate: Decimal | None = None,
    status: JournalEntryStatus = JournalEntryStatus.POSTED,
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    tags: dict[str, Any] | None = None,
    event_type: str | None = None,
) -> JournalEntry:
    return make_entry(
        user_id,
        entry_date,
        memo,
        [
            (debit_account, Direction.DEBIT, amount, currency, fx_rate),
            (credit_account, Direction.CREDIT, amount, currency, fx_rate),
        ],
        status=status,
        source_type=source_type,
        tags=tags,
        event_type=event_type,
    )


async def post_lines(
    db: AsyncSession,
    user_id: UUID,
    entry_date: date,
    memo: str,
    lines: list[tuple[Any, ...]],
    *,
    status: JournalEntryStatus = JournalEntryStatus.POSTED,
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    tags: dict[str, Any] | None = None,
    event_type: str | None = None,
    commit: bool = False,
) -> JournalEntry:
    entry = make_entry(
        user_id, entry_date, memo, lines, status=status, source_type=source_type, tags=tags, event_type=event_type
    )
    db.add(entry)
    await (db.commit() if commit else db.flush())
    return entry


async def post_pair(
    db: AsyncSession,
    user_id: UUID,
    entry_date: date,
    memo: str,
    debit_account: Account,
    credit_account: Account,
    amount: Decimal | str,
    *,
    currency: str | None = None,
    fx_rate: Decimal | None = None,
    status: JournalEntryStatus = JournalEntryStatus.POSTED,
    source_type: JournalEntrySourceType = JournalEntrySourceType.MANUAL,
    tags: dict[str, Any] | None = None,
    event_type: str | None = None,
    commit: bool = False,
) -> JournalEntry:
    ccy = currency if currency is not None else (debit_account.currency or "SGD")
    return await post_lines(
        db,
        user_id,
        entry_date,
        memo,
        [
            (debit_account, Direction.DEBIT, amount, ccy, fx_rate),
            (credit_account, Direction.CREDIT, amount, ccy, fx_rate),
        ],
        status=status,
        source_type=source_type,
        tags=tags,
        event_type=event_type,
        commit=commit,
    )


async def seed_fx_rates(
    db: AsyncSession, *rates: tuple[str, str, Decimal | str, date], commit: bool = True
) -> list[FxRate]:
    models = [
        FxRate(base_currency=b, quote_currency=q, rate=Decimal(str(r)), rate_date=d, source="test")
        for b, q, r, d in rates
    ]
    db.add_all(models)
    await (db.commit() if commit else db.flush())
    return models


async def seed_valuations(
    db: AsyncSession,
    user_id: UUID,
    *specs: tuple[Any, ...],
    commit: bool = False,
) -> list[ManualValuationSnapshot]:
    snaps = [
        ManualValuationSnapshot(
            user_id=user_id,
            component_type=spec[0],
            liquidity_class=spec[1],
            value=Decimal(str(spec[2])),
            currency=spec[3],
            as_of_date=spec[4],
            source=spec[5],
            **(spec[6] if len(spec) > 6 else {}),
        )
        for spec in specs
    ]
    db.add_all(snaps)
    await (db.commit() if commit else db.flush())
    return snaps


@contextmanager
def count_sql_statements(db_engine: Any) -> Iterator[dict[str, int]]:
    counter = {"count": 0}
    with capture_sql(db_engine) as stmts:
        try:
            yield counter
        finally:
            counter["count"] = len(stmts)


async def all_pages(
    client: Any, path: str, params: dict[str, Any], *, limit: int, item_key: str
) -> tuple[list[Any], int]:
    items: list[Any] = []
    offset = 0
    total: int | None = None
    while True:
        resp = await client.get(path, params={**params, "limit": limit, "offset": offset})
        assert resp.status_code == 200, resp.text
        page = resp.json()
        assert (page["limit"], page["offset"]) == (limit, offset)
        if total is None:
            total = page["total"]
        assert page["total"] == total
        assert len(page[item_key]) == min(limit, max(total - offset, 0))
        items.extend(page[item_key])
        offset += limit
        if offset >= total:
            return items, total


YEAR_ENTRY_COUNT = 1000
YEAR_PERIOD = {"start_date": "2026-01-01", "end_date": "2026-12-31", "as_of_date": "2026-12-31", "currency": "SGD"}
JUNE_PERIOD = {"start_date": "2026-06-01", "end_date": "2026-06-30", "as_of_date": "2026-06-30", "currency": "SGD"}


async def seed_ready_package_state(
    db: AsyncSession,
    user_id: UUID,
    monkeypatch: Any,
    *,
    opening_date: date = date(2025, 1, 1),
    opening_cash: Decimal = Decimal("10000"),
    with_card: bool = False,
) -> tuple[Account, Account, Account]:
    from hashlib import sha256
    from src.extraction import BankStatementStatus
    from src.extraction.orm.statement_summary import StatementSummary

    monkeypatch.setattr(settings, "enable_ai_classification", True)
    cats = {
        "Salary credit": TransactionCategory.SALARY,
        "Rent debit": TransactionCategory.HOUSING,
        "Buy security": TransactionCategory.TRANSFER,
    }

    async def proposer(txns, _policy):
        return [
            CategoryProposal(category=cats[i.description].value, confidence=99, reason="readiness-fixture")
            for i in txns
        ]

    monkeypatch.setattr(transaction_classification, "propose_categories", proposer)
    bank, securities, income = await seed_accounts(
        db, user_id, ("DBS", AccountType.ASSET), ("Securities", AccountType.ASSET), ("Salary", AccountType.INCOME)
    )
    # A package is only ready when every account has a confirmed nature (#3508).
    bank.nature, securities.nature = AccountNature.CASH, AccountNature.LISTED_SECURITY
    income.nature = AccountNature.OPERATING_INCOME
    await initialize_opening_positions(
        db,
        user_id,
        entry_date=opening_date,
        balances={bank.id: opening_cash, securities.id: Decimal("0")},
        currency="SGD",
        base_currency="SGD",
    )
    if with_card:
        [card] = await seed_accounts(db, user_id, ("Visa card", AccountType.LIABILITY))
        card.nature = AccountNature.CREDIT_CARD
        db.add(
            StatementSummary(
                user_id=user_id,
                file_hash=sha256(f"{user_id}:{card.id}:2026-05-01".encode()).hexdigest(),
                institution="DBS",
                account_id=card.id,
                currency="SGD",
                period_start=date(2026, 5, 1),
                period_end=date(2026, 5, 28),
                opening_balance=Decimal("1000.00"),
                closing_balance=Decimal("1200.00"),
                status=BankStatementStatus.APPROVED,
            )
        )
    await _ingest_reviewed_bank_statement(db, user_id=user_id, bank=bank, securities_id=securities.id)
    await db.commit()
    return bank, securities, income


async def seed_reviewed_statement(db: AsyncSession, user_id: UUID, monkeypatch: Any) -> StockPrice:
    await seed_ready_package_state(db, user_id, monkeypatch)
    [brokerage] = await seed_accounts(db, user_id, ("Brokerage", AccountType.ASSET))
    price = StockPrice(
        symbol="AAPL", price=Decimal("125.05"), currency="SGD", price_date=date(2026, 6, 30), source="recorded-provider"
    )
    db.add_all(
        [
            ManualValuationSnapshot(
                user_id=user_id,
                component_type=ManualValuationComponentType.PROPERTY_VALUE,
                liquidity_class=ManualValuationLiquidityClass.ILLIQUID,
                value=Decimal("250000.00"),
                currency="SGD",
                as_of_date=date(2026, 6, 20),
                source="Property appraisal",
            ),
            _make_managed_position(
                user_id,
                brokerage.id,
                "AAPL",
                quantity=Decimal("10"),
                cost_basis=Decimal("1000.00"),
                acquisition_date=date(2026, 6, 2),
            ),
            _make_atomic_position(
                user_id,
                "AAPL",
                broker="Brokerage",
                quantity=Decimal("10"),
                market_value=Decimal("1200.00"),
                snapshot_date=date(2026, 6, 30),
                dedup_hash="s8-aapl-2026-06-30",
            ),
            price,
        ]
    )
    await db.commit()
    return price


def _package_contract_fixture(
    framework_id: PersonalReportingFrameworkId | None = None,
) -> PersonalReportPackageContractResponse:
    return PersonalReportPackageContractResponse.model_validate(
        {**PERSONAL_REPORT_PACKAGE_CONTRACT, "selected_framework_id": framework_id.value if framework_id else None}
    )


def _package_notes_fixture() -> PersonalReportPackageNotesResponse:
    return PersonalReportPackageNotesResponse.model_validate(PERSONAL_REPORT_PACKAGE_NOTES)


def _package_document(
    *,
    readiness_state: str,
    blocking_count: int,
    section_label: str,
    lifecycle: PersonalReportPackageDocumentLifecycle,
    snapshot_id,
    frozen_at,
) -> PersonalReportPackageDocument:
    return PersonalReportPackageDocument.model_validate(
        {
            "schema_version": "2",
            "lifecycle": lifecycle,
            "snapshot_id": snapshot_id,
            "generated_at": datetime(2025, 12, 31, tzinfo=UTC),
            "frozen_at": frozen_at,
            "package_id": "personal-financial-report-package",
            "status": "draft",
            "context": {
                "framework_id": "personal_us_gaap_like",
                "start_date": "2025-01-01",
                "end_date": "2025-12-31",
                "as_of_date": "2025-12-31",
                "currency": "SGD",
            },
            "contract": _package_contract_fixture(PersonalReportingFrameworkId.US_GAAP_LIKE),
            "readiness": {
                "package_id": "personal-financial-report-package",
                "state": readiness_state,
                "label": readiness_state.title(),
                "action_href": "/reports?tab=package",
                "blocking_count": blocking_count,
                "blockers": [],
                "input_coverage": {
                    "manifest_decision_count": 1,
                    "authoritative_input_count": 1,
                    "unproven_input_count": 0,
                },
            },
            "framework_policy": {
                "result_id": "policy-result:test",
                "framework_id": "personal_us_gaap_like",
                "matrix_version": "1.0",
                "report_period_start": "2025-01-01",
                "report_period_end": "2025-12-31",
                "generated_at": "2025-12-31",
                "required_statements": ["balance_sheet", "income_statement", "cash_flow"],
                "decisions": [],
                "gaps": [],
            },
            "input_manifest": [
                {
                    "decision_id": str(uuid4()),
                    "input_refs": ["source_document:stmt-1"],
                    "target_kind": "journal_command",
                    "target_id": "entry-1",
                    "target_version": "1",
                    "assertion_kind": "ledger_authority",
                    "assertion_id": "fixture",
                    "assertion_version": "1",
                    "authority_tier": "CODE-ONLY",
                }
            ],
            "sections": {
                "balance_sheet": {
                    "as_of_date": "2025-12-31",
                    "currency": "SGD",
                    "assets": [],
                    "liabilities": [],
                    "equity": [],
                    "total_assets": "100.00",
                    "total_liabilities": "0.00",
                    "total_equity": "100.00",
                    "net_income": "25.00",
                    "unrealized_fx_gain_loss": "0.00",
                    "net_worth_adjustment_gain_loss": "0.00",
                    "equation_delta": "0.00",
                    "is_balanced": True,
                },
                "income_statement": {
                    "start_date": "2025-01-01",
                    "end_date": "2025-12-31",
                    "currency": "SGD",
                    "income": [],
                    "expenses": [],
                    "total_income": "125.00",
                    "total_expenses": "100.00",
                    "net_income": "25.00",
                    "trends": [],
                },
                "cash_flow": {
                    "start_date": "2025-01-01",
                    "end_date": "2025-12-31",
                    "currency": "SGD",
                    "proof_state": "proven",
                    "proof_reasons": [],
                    "operating": [],
                    "investing": [],
                    "financing": [],
                    "summary": {
                        "operating_activities": "25.00",
                        "investing_activities": "0.00",
                        "financing_activities": "0.00",
                        "net_cash_flow": "25.00",
                        "beginning_cash": "75.00",
                        "ending_cash": "100.00",
                    },
                },
                "investment_performance": {
                    "period_start": "2025-01-01",
                    "period_end": "2025-12-31",
                    "as_of_date": "2025-12-31",
                    "currency": "SGD",
                    "xirr": "0.00",
                    "time_weighted_return": "0.00",
                    "money_weighted_return": "0.00",
                    "realized_pnl": "0.00",
                    "unrealized_pnl": "0.00",
                    "dividend_income": "0.00",
                    "dividend_yield": "0.00",
                    "holdings": [],
                    "allocation": [],
                    "data_freshness": {"latest_price_date": None, "market_data_provider": None, "stale": False},
                    "source_links": ["source_document:stmt-1"],
                    "notes": [],
                },
                "annualized_income_long_term": {
                    "section_id": "annualized_income_long_term",
                    "label": "Annualized Income & Long-Term Compensation",
                    "as_of_date": "2025-12-31",
                    "trailing_period_start": "2025-01-01",
                    "trailing_period_end": "2025-12-31",
                    "trailing_period_days": 365,
                    "income": {
                        "annualized_salary": "100.00",
                        "annualized_bonus": "0.00",
                        "annualized_dividend": "0.00",
                        "annualized_total": "100.00",
                        "currency": "SGD",
                        "calculation_basis": "fixture",
                    },
                    "restricted_holdings": [],
                    "restricted_fair_value_total": "0.00",
                    "restricted_fair_value_total_currency": "SGD",
                    "net_worth_treatment": {
                        "liquid_net_worth_default": "exclude_restricted_holdings",
                        "restricted_wealth_basis": "fixture",
                        "include_restricted_query": "/api/reports/balance-sheet?include_restricted=true",
                        "exclude_restricted_query": "/api/reports/balance-sheet?include_restricted=false",
                    },
                    "notes": [],
                },
                "notes": _package_notes_fixture().model_dump(mode="json"),
                "traceability_appendix": {
                    "section_id": "traceability_appendix",
                    "label": "Traceability Appendix",
                    "status": "ready",
                    "lines": [
                        {
                            "line_id": "balance_sheet.total_assets",
                            "section_id": "balance_sheet",
                            "label": section_label,
                            "amount_field": "total_assets",
                            "currency_field": "currency",
                            "source_state": "ledger_posted",
                            "source_anchor": {
                                "state": "available",
                                "source_types": ["bank_statement"],
                                "identifiers": ["source_document:stmt-1"],
                            },
                            "ledger_anchor": {
                                "state": "available",
                                "entry_statuses": ["posted"],
                                "identifiers": ["journal_line:line-1"],
                            },
                            "anchor_count": 2,
                            "blocker_codes": [],
                        },
                        {
                            "line_id": "notes.non_compliance_statement",
                            "section_id": "notes",
                            "label": "Package Non-Compliance Statement",
                            "amount_field": None,
                            "currency_field": None,
                            "source_state": "package_contract",
                            "source_anchor": {
                                "state": "available",
                                "source_types": ["package_contract"],
                                "identifiers": ["package_contract:personal-financial-report-package"],
                            },
                            "ledger_anchor": {"state": "not_applicable", "entry_statuses": [], "identifiers": []},
                            "anchor_count": 1,
                            "blocker_codes": [],
                        },
                    ],
                    "completeness_warnings": [],
                },
            },
        }
    )


async def _patch_package_snapshot_inputs(
    monkeypatch: Any, *, readiness_state: str, blocking_count: int, section_label: str = "Total Assets"
) -> None:
    class FakePackageAssembler:
        assemble = AsyncMock(
            side_effect=lambda *_a, **kw: _package_document(
                readiness_state=readiness_state,
                blocking_count=blocking_count,
                section_label=section_label,
                lifecycle=kw["lifecycle"],
                snapshot_id=kw["snapshot_id"],
                frozen_at=kw["frozen_at"],
            )
        )

    monkeypatch.setattr("src.routers.reports.PackageAssembler", FakePackageAssembler)
