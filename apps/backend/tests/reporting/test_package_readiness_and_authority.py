from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

import src.reporting.extension.package_document as package_document_mod
from src.audit import TraceScope, current_authoritative_trace_decision_projection
from src.audit.money import Money
from src.config import settings
from src.reconciliation.extension import transaction_classification
from src.reconciliation.extension.transaction_classification import CategoryProposal, TransactionCategory
from src.ledger import AccountType, Entry, initialize_opening_positions, post_entry
from src.reporting import PackageAssembler, current_package_readiness
from src.request_context import RequestContext
from src.routers.reports import (
    PackageSnapshotExportFormat,
    export_personal_report_package_snapshot,
    generate_personal_report_package_snapshot,
    get_personal_report_package_snapshot,
)
from src.schemas.reporting import (
    PersonalReportingFrameworkId,
    PersonalReportPackageGenerateRequest,
    PersonalReportPackageReadinessState,
    PersonalReportPackageSnapshotStatus,
)
from tests._support.statement_fixtures import ingest_reviewed_bank_statement, stream_body
from tests.factories import UserFactory
from tests.reporting._report_fixtures import (
    JUNE_PERIOD,
    seed_accounts,
    seed_ready_package_state,
    seed_reviewed_statement,
)

PERIOD = {
    "framework_id": PersonalReportingFrameworkId.US_GAAP_LIKE,
    "start_date": date(2026, 6, 1),
    "end_date": date(2026, 6, 30),
    "as_of_date": date(2026, 6, 30),
    "currency": "SGD",
}


async def test_reporting_package_document_15_first_evaluation_sees_the_decisions_it_writes(
    db: AsyncSession, test_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_reviewed_statement(db, test_user.id, monkeypatch)
    proj = current_authoritative_trace_decision_projection(TraceScope.tenant(test_user.id)).subquery()
    before = set((await db.execute(select(proj.c.decision_id))).scalars())
    first = await PackageAssembler().assemble(db, user_id=test_user.id, **PERIOD)
    written = set((await db.execute(select(proj.c.decision_id))).scalars()) - before
    second = await PackageAssembler().assemble(db, user_id=test_user.id, **PERIOD)
    assert len(written) == 1 and written <= {e.decision_id for e in first.input_manifest}
    assert [e.model_dump(mode="json") for e in first.input_manifest] == [
        e.model_dump(mode="json") for e in second.input_manifest
    ]
    assert first.readiness.model_dump(mode="json") == second.readiness.model_dump(mode="json")


async def _assert_prior_period_lifecycle(db, user_id: UUID, monkeypatch: pytest.MonkeyPatch, prior_date: date):
    monkeypatch.setattr(settings, "enable_ai_classification", True)
    cats = {
        "Salary credit": TransactionCategory.SALARY,
        "Rent debit": TransactionCategory.HOUSING,
        "Buy security": TransactionCategory.TRANSFER,
    }

    async def proposer(txns, _p):
        return [
            CategoryProposal(category=cats[i.description].value, confidence=99, reason="period-fixture") for i in txns
        ]

    monkeypatch.setattr(transaction_classification, "propose_categories", proposer)
    bank, securities, income, expense = await seed_accounts(
        db,
        user_id,
        ("DBS", AccountType.ASSET),
        ("Securities", AccountType.ASSET),
        ("Prior income", AccountType.INCOME),
        ("Prior expense", AccountType.EXPENSE),
    )
    await initialize_opening_positions(
        db,
        user_id,
        entry_date=date(2025, 1, 1),
        balances={bank.id: Decimal("9930"), securities.id: Decimal("0")},
        currency="SGD",
        base_currency="SGD",
    )
    for debit, credit, amt in ((bank, income, "100"), (expense, bank, "30")):
        await post_entry(
            db,
            user_id=user_id,
            entry_date=prior_date,
            memo="Prior",
            entry=Entry.transfer(debit=debit.id, credit=credit.id, money=Money(Decimal(amt), "SGD")),
            base_currency="SGD",
        )
    await ingest_reviewed_bank_statement(db, user_id=user_id, bank=bank, securities_id=securities.id)
    await db.commit()

    req = PersonalReportPackageGenerateRequest(
        framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 30),
        as_of_date=date(2026, 6, 30),
        currency="SGD",
    )
    snap = await generate_personal_report_package_snapshot(RequestContext(db, user_id), request=req)
    doc = snap.document
    assert (
        doc.sections.balance_sheet.net_income,
        doc.sections.income_statement.net_income,
        doc.sections.cash_flow.summary.beginning_cash,
        doc.sections.cash_flow.summary.ending_cash,
    ) == (Decimal("4070.00"), Decimal("4000.00"), Decimal("10000.00"), Decimal("13000.00"))
    assert (
        doc.readiness.state is PersonalReportPackageReadinessState.READY
        and snap.status is PersonalReportPackageSnapshotStatus.TRUSTED
    )
    frozen = doc.model_dump(mode="json")
    exported = {}
    for fmt in (PackageSnapshotExportFormat.JSON, PackageSnapshotExportFormat.CSV):
        body = await stream_body(
            await export_personal_report_package_snapshot(snap.id, RequestContext(db, user_id), fmt)
        )
        exported[fmt] = body
        assert (
            ("4070.00" in body if fmt is PackageSnapshotExportFormat.JSON else True)
            and "14000.00" in body
            and "4000.00" in body
        )

    await post_entry(
        db,
        user_id=user_id,
        entry_date=date(2026, 7, 1),
        memo="Later",
        entry=Entry.transfer(debit=bank.id, credit=income.id, money=Money(Decimal("250"), "SGD")),
        base_currency="SGD",
    )
    await db.commit()
    assert (await get_personal_report_package_snapshot(snap.id, RequestContext(db, user_id))).document.model_dump(
        mode="json"
    ) == frozen
    for fmt, orig in exported.items():
        assert (
            await stream_body(await export_personal_report_package_snapshot(snap.id, RequestContext(db, user_id), fmt))
            == orig
        )
    return req


async def test_reporting_package_document_11_prior_period_package_lifecycle(db, test_user, monkeypatch) -> None:
    await _assert_prior_period_lifecycle(db, test_user.id, monkeypatch, date(2026, 5, 1))
    second_user = await UserFactory.create_async(db)
    req = await _assert_prior_period_lifecycle(db, second_user.id, monkeypatch, date(2025, 12, 1))

    real_sections = PackageAssembler._sections
    for sec_name in ("balance_sheet", "income_statement"):

        async def bad_sections(self, *args, _sn=sec_name, **kwargs):
            secs = await real_sections(self, *args, **kwargs)
            getattr(secs, _sn).net_income += Decimal("1.00")
            return secs

        monkeypatch.setattr(PackageAssembler, "_sections", bad_sections)
        invalid = await generate_personal_report_package_snapshot(RequestContext(db, second_user.id), request=req)
        assert invalid.status is PersonalReportPackageSnapshotStatus.DRAFT and "statement_net_income_mismatch" in {
            b.code for b in invalid.document.readiness.blockers
        }
