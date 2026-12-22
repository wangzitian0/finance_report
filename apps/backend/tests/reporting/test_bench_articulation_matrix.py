from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.advisor.base.prompt import DISCLAIMER_EN, get_ai_advisor_prompt
from src.audit import JournalEntrySourceType
from src.extraction import BankStatementStatus, TransactionDirection
from src.extraction.base.source_vocabulary import Stage1Status
from src.extraction.base.validation import evaluate_statement_balance
from src.extraction.data.account_coverage import StatementCoverageRow, _coverage_issues
from src.extraction.extension.deduplication import DeduplicationService
from src.extraction.extension.statement_posting import (
    is_high_confidence_auto_approve_candidate,
    try_auto_post_statement_opening_balance,
)
from src.extraction.extension.statement_workflow import reject_statement_workflow
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    account_service,
    calculate_account_balance,
    submit_system_journal_entry,
)
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.ledger.splits import calculate_reconciliation_adjustment
from src.pricing.base.manual_valuation import ManualValuationComponentType, ManualValuationLiquidityClass
from src.reconciliation.extension.anomaly import detect_anomalies
from src.reporting import (
    EquationDiagnosticCategory,
    diagnose_equation_imbalance,
    generate_balance_sheet,
    generate_cash_flow,
    generate_income_statement,
)
from src.request_context import RequestContext
from src.routers.reports import (
    PackageSnapshotExportFormat,
    export_personal_report_package_snapshot,
    generate_personal_report_package_snapshot,
)
from src.schemas import PersonalReportingFrameworkId, PersonalReportPackageGenerateRequest
from src.schemas.extraction import AccountCoverageIssueType
from tests.factories import AtomicTransactionFactory, StatementSummaryFactory
from tests.reporting._report_fixtures import (
    _patch_package_snapshot_inputs,
    make_entry,
    make_pair_entry,
    post_pair,
    seed_accounts,
    seed_fx_rates,
    seed_valuations,
)


def _check_bs(
    bs: dict, assets: str | Decimal | None = None, liab: str | None = None, eq: str | None = None, ni: str | None = None
) -> None:
    for k, v in (("total_assets", assets), ("total_liabilities", liab), ("total_equity", eq), ("net_income", ni)):
        if v is not None:
            assert bs[k] == Decimal(str(v))
    assert bs["is_balanced"] is True and bs["equation_delta"] == Decimal("0.00")


async def test_bench_cases_1_3_5_6_multistep_rollforwards(db: AsyncSession, test_user_id) -> None:
    cash, eq, sal, bon, exp, card, art, gain, tax = await seed_accounts(
        db,
        test_user_id,
        ("Cash", AccountType.ASSET),
        ("Equity", AccountType.EQUITY),
        ("Salary", AccountType.INCOME),
        ("Bonus", AccountType.INCOME),
        ("Expenses", AccountType.EXPENSE),
        ("Card", AccountType.LIABILITY),
        ("Art", AccountType.ASSET),
        ("Gain", AccountType.INCOME),
        ("Tax", AccountType.EXPENSE),
    )
    for dt, memo, d_acc, c_acc, amt in (
        (date(2025, 1, 1), "Open", cash, eq, "15450.75"),
        (date(2025, 1, 15), "Sal", cash, sal, "5000.00"),
        (date(2025, 1, 20), "Exp", exp, cash, "5179.52"),
        (date(2025, 2, 15), "Sal", cash, sal, "5000.00"),
        (date(2025, 2, 20), "Bon", cash, bon, "1000.00"),
        (date(2025, 2, 25), "Exp", exp, cash, "3021.23"),
        (date(2025, 3, 15), "Sal", cash, sal, "5000.00"),
        (date(2025, 3, 25), "Exp", exp, cash, "1950.00"),
    ):
        db.add(make_pair_entry(test_user_id, dt, memo, d_acc, c_acc, amt))
    await db.commit()
    bs_q1 = await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 3, 31), currency="SGD")
    _check_bs(bs_q1, "21300.00", "0.00", "15450.75", "5849.25")
    is_q1 = await generate_income_statement(
        db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 3, 31), currency="SGD"
    )
    assert (is_q1["total_income"], is_q1["total_expenses"], is_q1["net_income"]) == (
        Decimal("16000.00"),
        Decimal("10150.75"),
        bs_q1["net_income"],
    )
    cf_q1 = await generate_cash_flow(
        db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 3, 31), currency="SGD"
    )
    assert (cf_q1["summary"]["net_cash_flow"], cf_q1["summary"]["ending_cash"], cf_q1["cash_bridge"]["reconciles"]) == (
        Decimal("21300.00"),
        Decimal("21300.00"),
        True,
    )

    await post_pair(db, test_user_id, date(2025, 4, 15), "Apr Sal", cash, sal, "5000.00")
    await post_pair(db, test_user_id, date(2025, 4, 25), "Apr Exp", exp, cash, "2100.00", commit=True)
    _check_bs(
        await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD"),
        "24200.00",
        "0.00",
        "15450.75",
        "8749.25",
    )

    await seed_fx_rates(db, ("USD", "SGD", "1.35", date(2025, 4, 30)), commit=False)
    await seed_valuations(
        db,
        test_user_id,
        (
            ManualValuationComponentType.PROPERTY_VALUE,
            ManualValuationLiquidityClass.ILLIQUID,
            "350000.00",
            "USD",
            date(2025, 4, 30),
            "DocuBench",
        ),
    )
    db.add(
        make_entry(
            test_user_id,
            date(2025, 4, 15),
            "Payroll",
            [(cash, Direction.DEBIT, "8000"), (tax, Direction.DEBIT, "2000"), (sal, Direction.CREDIT, "10000")],
        )
    )
    await db.commit()
    _check_bs(
        await generate_balance_sheet(
            db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD", include_restricted=False
        ),
        "32200.00",
    )
    bs_comp = await generate_balance_sheet(
        db, test_user_id, as_of_date=date(2025, 4, 30), currency="SGD", include_restricted=True
    )
    assert bs_comp["net_worth_adjustment_gain_loss"] == Decimal("350000.00") * Decimal("1.35")

    await post_pair(db, test_user_id, date(2025, 5, 10), "Card dining", exp, card, "1200.00")
    await post_pair(db, test_user_id, date(2025, 5, 5), "Overdraft", exp, cash, "40000.00", commit=True)
    assert (
        await generate_balance_sheet(
            db, test_user_id, as_of_date=date(2025, 5, 15), currency="SGD", include_restricted=False
        )
    )["total_assets"] < 0
    await post_pair(db, test_user_id, date(2025, 5, 25), "Pay card", card, cash, "1200.00")
    await post_pair(db, test_user_id, date(2025, 5, 25), "Buy Art", art, cash, "4000.00")
    db.add(
        make_entry(
            test_user_id,
            date(2025, 5, 25),
            "Sell Art",
            [(cash, Direction.DEBIT, "6500"), (art, Direction.CREDIT, "4000"), (gain, Direction.CREDIT, "2500")],
        )
    )
    await db.commit()
    _check_bs(
        await generate_balance_sheet(
            db, test_user_id, as_of_date=date(2025, 5, 31), currency="SGD", include_restricted=False
        ),
        None,
        "0.00",
    )


@pytest.mark.uc("UC-06")
async def test_flow_2_batch_multimonth_continuity_and_gap_detection(db: AsyncSession, test_user_id) -> None:
    acc_id, now = uuid4(), datetime.now(UTC)
    s1 = StatementCoverageRow(
        id=uuid4(),
        account_id=acc_id,
        currency="SGD",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 1, 31),
        opening_balance=Decimal("10000.00"),
        closing_balance=Decimal("15271.23"),
        updated_at=now,
    )
    s_zero = StatementCoverageRow(
        id=uuid4(),
        account_id=acc_id,
        currency="SGD",
        period_start=date(2025, 4, 1),
        period_end=date(2025, 4, 30),
        opening_balance=Decimal("15271.23"),
        closing_balance=Decimal("18500.00"),
        updated_at=now,
    )
    s_gap = StatementCoverageRow(
        id=uuid4(),
        account_id=acc_id,
        currency="SGD",
        period_start=date(2025, 4, 1),
        period_end=date(2025, 4, 30),
        opening_balance=Decimal("16000.00"),
        closing_balance=Decimal("18500.00"),
        updated_at=now,
    )
    assert _coverage_issues([s1, s_zero], "SGD") == [] and any(
        i.type == AccountCoverageIssueType.GAP and i.delta == Decimal("728.77")
        for i in _coverage_issues([s1, s_gap], "SGD")
    )

    cash, salary = await seed_accounts(
        db, test_user_id, ("DBS Checking", AccountType.ASSET), ("Salary Income", AccountType.INCOME)
    )
    for ps, pe, ob, cb, ed, amt, op in (
        (date(2025, 6, 1), date(2025, 6, 30), "15000", "18000", date(2025, 6, 15), "3000", "jun"),
        (date(2025, 1, 1), date(2025, 1, 31), "10000", "12000", date(2025, 1, 15), "2000", "jan"),
    ):
        stmt = StatementSummaryFactory.build(
            user_id=test_user_id,
            account_id=cash.id,
            institution="DBS",
            currency="SGD",
            period_start=ps,
            period_end=pe,
            opening_balance=Decimal(ob),
            closing_balance=Decimal(cb),
            status=BankStatementStatus.APPROVED,
        )
        db.add(stmt)
        await db.flush()
        await submit_system_journal_entry(
            db,
            user_id=test_user_id,
            entry_date=ed,
            memo=op,
            lines_data=[
                {"account_id": cash.id, "direction": Direction.DEBIT, "amount": Decimal(amt), "currency": "SGD"},
                {"account_id": salary.id, "direction": Direction.CREDIT, "amount": Decimal(amt), "currency": "SGD"},
            ],
            base_currency="SGD",
            operation=f"bench-flow2-{op}",
        )
        await try_auto_post_statement_opening_balance(db, stmt, test_user_id, base_currency="SGD")
    gap_eq = await account_service.get_or_create_unexplained_gap_equity_account(db, test_user_id, "SGD")
    assert await calculate_account_balance(db, gap_eq.id, test_user_id) == Decimal("3000.00")
    _check_bs(
        await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 6, 30), currency="SGD"),
        "18000.00",
        "0.00",
        "13000.00",
        "5000.00",
    )
    stmt_mid = StatementSummaryFactory.build(
        user_id=test_user_id,
        account_id=cash.id,
        institution="DBS",
        currency="SGD",
        period_start=date(2025, 2, 1),
        period_end=date(2025, 5, 31),
        opening_balance=Decimal("12000"),
        closing_balance=Decimal("15000"),
        status=BankStatementStatus.APPROVED,
    )
    db.add(stmt_mid)
    await db.flush()
    await submit_system_journal_entry(
        db,
        user_id=test_user_id,
        entry_date=date(2025, 3, 15),
        memo="mid",
        lines_data=[
            {"account_id": cash.id, "direction": Direction.DEBIT, "amount": Decimal("3000"), "currency": "SGD"},
            {"account_id": salary.id, "direction": Direction.CREDIT, "amount": Decimal("3000"), "currency": "SGD"},
        ],
        base_currency="SGD",
        operation="bench-flow2-mid",
    )
    await try_auto_post_statement_opening_balance(db, stmt_mid, test_user_id, base_currency="SGD")
    assert await calculate_account_balance(db, gap_eq.id, test_user_id) == Decimal("0.00")
    _check_bs(
        await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 6, 30), currency="SGD"),
        "18000.00",
        "0.00",
        "10000.00",
        "8000.00",
    )


async def test_flow_4_6_7_8_9_10_18_24_25_27_29_30_triage_and_audit(db: AsyncSession, test_user_id) -> None:
    cash, eq, sal, exp = await seed_accounts(
        db,
        test_user_id,
        ("Cash", AccountType.ASSET),
        ("Capital", AccountType.EQUITY),
        ("Salary", AccountType.INCOME),
        ("Rent", AccountType.EXPENSE),
    )
    digest = hashlib.sha256(b"RECEIPT_OCR_CONTENT").hexdigest()
    draft = make_pair_entry(
        test_user_id,
        date(2025, 3, 1),
        "Draft",
        cash,
        eq,
        "1200",
        status=JournalEntryStatus.DRAFT,
        source_type=JournalEntrySourceType.AUTO_PARSED,
    )
    db.add(draft)
    await db.commit()
    _check_bs(await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 3, 1), currency="SGD"), "0.00")
    draft.status = JournalEntryStatus.POSTED
    await post_pair(
        db, test_user_id, date(2025, 3, 2), f"Receipt [sha256:{digest}] [stmt_772]", exp, cash, "8.50", commit=True
    )
    assert (await generate_balance_sheet(db, test_user_id, as_of_date=date(2025, 3, 2), currency="SGD"))[
        "total_assets"
    ] == Decimal("1191.50")
    assert (
        calculate_reconciliation_adjustment(bank_balance=Decimal("2500.02"), book_balance=Decimal("2500.00")).is_gain
        is True
    )
    await post_pair(db, test_user_id, date(2025, 1, 15), "Jan Sal", cash, sal, "5000")
    await post_pair(db, test_user_id, date(2025, 1, 25), "Jan Rent", exp, cash, "2000")
    await post_pair(db, test_user_id, date(2025, 2, 15), "Feb Sal", cash, sal, "5000")
    await post_pair(db, test_user_id, date(2025, 2, 25), "Feb Rent", exp, cash, "2200", commit=True)
    assert (
        await generate_income_statement(
            db, test_user_id, start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), currency="SGD"
        )
    )["net_income"] == Decimal("3000.00")
    assert (
        await generate_income_statement(
            db, test_user_id, start_date=date(2025, 2, 1), end_date=date(2025, 2, 28), currency="SGD"
        )
    )["net_income"] == Decimal("2800.00")
    assert any(
        "stmt_772" in entry.memo
        for _l, entry in (
            await db.execute(
                select(JournalLine, JournalEntry)
                .join(JournalEntry, JournalLine.journal_entry_id == JournalEntry.id)
                .where(JournalLine.account_id == cash.id)
            )
        ).all()
    )

    assert not evaluate_statement_balance(
        opening=Decimal("5000.00"),
        closing=Decimal("4600.00"),
        currency=None,
        currency_balances=None,
        transactions=[{"amount": "200.00", "direction": "OUT"}],
    )["balance_valid"]
    stmt = StatementSummary(
        user_id=test_user_id,
        account_id=cash.id,
        institution="DBS",
        file_hash="quarantine_flow9",
        currency="SGD",
        status=BankStatementStatus.PARSED,
        balance_validated=False,
        confidence_score=35,
    )
    db.add(stmt)
    await db.commit()
    assert is_high_confidence_auto_approve_candidate(stmt) is False
    rej = await reject_statement_workflow(
        db, stmt.id, test_user_id, reason="OCR_RESOLUTION_BELOW_THRESHOLD", base_currency="SGD"
    )
    assert (rej.status, rej.stage1_status, is_high_confidence_auto_approve_candidate(rej)) == (
        BankStatementStatus.REJECTED,
        Stage1Status.REJECTED,
        False,
    )
    kw = dict(
        user_id=uuid4(),
        txn_date=date(2025, 3, 15),
        amount=Decimal("250.00"),
        direction=TransactionDirection.OUT,
        description="OFFICE",
        balance_after=Decimal("8000.00"),
        occurrence_index=0,
    )
    assert DeduplicationService.calculate_transaction_hash(**kw) == DeduplicationService.calculate_transaction_hash(
        **kw
    )
    prompt = get_ai_advisor_prompt(
        {
            "advisor_context": "Statement stmt_2025_03_carson: Carson Bank",
            "total_assets": "12500.00 USD",
            "total_liabilities": "0.00 USD",
            "equity": "12500.00 USD",
        },
        language="en",
    )
    assert all(
        s in prompt
        for s in (
            "Statement stmt_2025_03_carson: Carson Bank",
            "12500.00 USD",
            DISCLAIMER_EN,
            "2. Stay read-only",
        )
    )
    assert diagnose_equation_imbalance(Decimal("0.00")).primary_category == EquationDiagnosticCategory.BALANCED
    assert (
        diagnose_equation_imbalance(Decimal("450.00"), unposted_draft_count=1).primary_category
        == EquationDiagnosticCategory.UNPOSTED_DRAFT
    )

    for i in range(30):
        await AtomicTransactionFactory.create_async(
            db,
            user_id=test_user_id,
            amount=Decimal("1.00"),
            direction=TransactionDirection.OUT,
            txn_date=date.today() - timedelta(days=i % 28 + 1),
            description="STREAMING SUB",
        )
    spike = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user_id,
        amount=Decimal("5000.00"),
        direction=TransactionDirection.OUT,
        txn_date=date.today(),
        description="STREAMING SUB",
    )
    await db.commit()
    assert any(a.anomaly_type == "LARGE_AMOUNT" for a in await detect_anomalies(db, spike, user_id=test_user_id))
