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
from src.ledger import AccountNature, AccountType, Entry, initialize_opening_positions, post_entry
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
PROJECTION_MARKER = "invalid_trace_records"
PROJECTION_RUN_BUDGET = 2


async def _seed_draft(db, user_id, monkeypatch) -> None:
    pass


async def _seed_blocked(db, user_id, monkeypatch) -> None:
    bank, _sec, inc = await seed_accounts(
        db, user_id, ("DBS", AccountType.ASSET), ("Securities", AccountType.ASSET), ("Salary", AccountType.INCOME)
    )
    await initialize_opening_positions(
        db,
        user_id,
        entry_date=date(2025, 1, 1),
        balances={bank.id: Decimal("10000"), _sec.id: Decimal("0")},
        currency="SGD",
        base_currency="SGD",
    )
    await post_entry(
        db,
        user_id=user_id,
        entry_date=date(2026, 6, 10),
        memo="Salary without a statement",
        entry=Entry.transfer(debit=bank.id, credit=inc.id, money=Money(Decimal("100"), "SGD")),
        base_currency="SGD",
    )
    await db.commit()


SEEDS = {
    "draft": (_seed_draft, PersonalReportPackageReadinessState.DRAFT, []),
    "blocked": (
        _seed_blocked,
        PersonalReportPackageReadinessState.BLOCKED,
        [("account_nature_unclassified", 2), ("cash_balance_input_missing", 1), ("cash_identity_missing", 1)],
    ),
    "ready": (seed_ready_package_state, PersonalReportPackageReadinessState.READY, []),
}


@pytest.mark.old_path
@pytest.mark.parametrize("fixture", sorted(SEEDS))
async def test_reporting_package_document_14_readiness_path_equals_full_assembly(
    db, test_user, monkeypatch, fixture
) -> None:
    seed, expected_state, expected_blockers = SEEDS[fixture]
    await seed(db, test_user.id, monkeypatch)
    real_traceability = package_document_mod.build_personal_report_package_traceability_payload
    trace_calls = 0

    async def counting_trace(**kwargs):
        nonlocal trace_calls
        trace_calls += 1
        return await real_traceability(**kwargs)

    monkeypatch.setattr(package_document_mod, "build_personal_report_package_traceability_payload", counting_trace)
    readiness = await PackageAssembler().evaluate_readiness(db, user_id=test_user.id, **PERIOD)
    assert trace_calls == 0
    doc = await PackageAssembler().assemble(db, user_id=test_user.id, **PERIOD)
    assert trace_calls == 1 and readiness.state is expected_state
    assert sorted((b.code, b.count) for b in readiness.blockers) == expected_blockers
    assert readiness.model_dump(mode="json") == doc.readiness.model_dump(mode="json")


@contextmanager
def _projection_reads(db_engine, user_id: UUID) -> Iterator[tuple[list[int], list[tuple[int, str]]]]:
    rows: list[int] = []
    captured: list[tuple[int, str]] = []
    user_token = str(user_id)

    def _record(conn, cursor, statement, parameters, context, executemany):
        if PROJECTION_MARKER in statement:
            param_text = repr(parameters)
            captured.append((cursor.rowcount, param_text[:160]))
            if user_token in param_text:
                rows.append(cursor.rowcount)

    event.listen(db_engine.sync_engine, "after_cursor_execute", _record)
    try:
        yield rows, captured
    finally:
        event.remove(db_engine.sync_engine, "after_cursor_execute", _record)


@pytest.mark.old_path
async def test_reporting_package_document_15_one_evaluation_reads_the_authority_projection_at_most_twice(
    client, db: AsyncSession, db_engine, test_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_reviewed_statement(db, test_user.id, monkeypatch)
    reads: dict[str, tuple[list[int], list[tuple[int, str]]]] = {}
    for label, path, extra in (
        ("GET /reports/package", "/reports/package", {}),
        (
            "GET /reports/package/line-details",
            "/reports/package/line-details",
            {"line_id": "balance_sheet.total_assets", "anchor": "ledger_anchor"},
        ),
        ("GET /reports/package/manifest-entries", "/reports/package/manifest-entries", {}),
    ):
        with _projection_reads(db_engine, test_user.id) as pair:
            resp = await client.get(path, params={**JUNE_PERIOD, **extra})
        assert resp.status_code == 200, (label, resp.text)
        reads[label] = pair
    with _projection_reads(db_engine, test_user.id) as pair:
        readiness = await current_package_readiness(
            db, user_id=test_user.id, as_of_date=date(2026, 6, 30), base_currency="SGD"
        )
    reads["current_package_readiness"] = pair
    proj = current_authoritative_trace_decision_projection(TraceScope.tenant(test_user.id)).subquery()
    dec_cnt = len((await db.execute(select(proj.c.decision_id))).all())
    assert readiness.input_coverage.manifest_decision_count > 0
    for label, (rows, captured) in reads.items():
        assert 1 <= len(rows) <= PROJECTION_RUN_BUDGET and max(rows) <= dec_cnt, (label, rows, captured)


@pytest.mark.old_path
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
    # A package is only ready when every account has a confirmed nature (#3508).
    bank.nature, securities.nature = AccountNature.CASH, AccountNature.LISTED_SECURITY
    income.nature, expense.nature = AccountNature.OPERATING_INCOME, AccountNature.OPERATING_EXPENSE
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


@pytest.mark.old_path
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
