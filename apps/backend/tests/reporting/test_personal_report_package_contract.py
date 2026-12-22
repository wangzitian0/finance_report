from __future__ import annotations

import csv
from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType, TraceDecisionRef, TraceEmitter, VersionedTraceRef
from src.audit.orm.trace_record import TraceRecordRow
from src.config import settings
from src.deps import PaginationParams
from src.extraction import (
    BankStatementStatus,
    DocumentType,
    EconomicIntent,
    ExtractedTransactionRow,
    Stage1Status,
    StatementSourceType,
    TransactionDirection,
)
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.extension.deduplication import DeduplicationService, dual_write_layer2
from src.extraction.extension.review_queue import create_entry_from_txn
from src.extraction.orm.layer2 import AssetType, AtomicPosition, AtomicTransaction
from src.portfolio.orm.portfolio import CostBasisMethod, ManagedPosition, PositionStatus
from src.extraction.orm.statement_summary import StatementSummary
from src.identity.extension.sql import User
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    JournalLineContribution,
    ResolvedJournalContribution,
)
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.ledger.extension.anchored_posting import submit_system_journal_entry
from src.platform import DomainError
from src.portfolio.orm.portfolio import DividendIncome
from src.pricing import ManualValuationBasis, ManualValuationComponentType, ManualValuationLiquidityClass, PriceSource
from src.pricing.orm.market_data_override import MarketDataOverride
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.reporting import (
    PERSONAL_REPORT_PACKAGE_CONTRACT,
    PERSONAL_REPORT_PACKAGE_NOTES,
    PackageAssembler,
    PackageDocumentVersionError,
    PackageSectionContribution,
    ReportType,
    build_personal_report_package_traceability_payload,
    package_preview,
    package_snapshot_document,
    package_snapshot_summary,
)
from src.reporting.orm.snapshot import ReportSnapshot
from src.request_context import RequestContext
from src.routers.reports import (
    PackageSnapshotExportFormat,
    export_personal_report_package_snapshot,
    generate_personal_report_package_snapshot,
    get_personal_report_package_snapshot,
    list_personal_report_package_snapshots,
    preview_personal_report_package,
)
from src.schemas import (
    PersonalReportingFrameworkId,
    PersonalReportPackageContractResponse,
    PersonalReportPackageDocument,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageGenerateRequest,
    PersonalReportPackageNotesResponse,
    PersonalReportPackageTraceabilityResponse,
)
from tests.factories import AccountFactory, AtomicTransactionFactory, UserFactory
from tests.reporting._report_fixtures import (
    _package_contract_fixture,
    _package_document,
    _package_notes_fixture,
    _patch_package_snapshot_inputs,
)
from tests.statement_ingestion import anchored_reviewed_posting_inputs

_PKG_REQ = PersonalReportPackageGenerateRequest(
    framework_id=PersonalReportingFrameworkId.US_GAAP_LIKE,
    start_date=date(2025, 1, 1),
    end_date=date(2025, 12, 31),
    as_of_date=date(2025, 12, 31),
    currency="SGD",
)


async def _install_trace_anchored_package_fixture(
    db: AsyncSession, test_user: User, monkeypatch: pytest.MonkeyPatch, *, fault_after_trace_flush: bool = False
) -> UUID:
    asset, income = (
        await AccountFactory.create_async(db, user_id=test_user.id, name="Anchored cash", type=AccountType.ASSET),
        await AccountFactory.create_async(db, user_id=test_user.id, name="Anchored income", type=AccountType.INCOME),
    )
    entry = await submit_system_journal_entry(
        db,
        user_id=test_user.id,
        entry_date=date(2025, 6, 30),
        memo="Package authority",
        lines_data=[
            {"account_id": asset.id, "direction": Direction.DEBIT, "amount": Decimal("100.00"), "currency": "SGD"},
            {"account_id": income.id, "direction": Direction.CREDIT, "amount": Decimal("100.00"), "currency": "SGD"},
        ],
        base_currency="SGD",
        operation=f"pkg-{uuid4().hex[:8]}",
    )
    await db.commit()
    disp_txn = await AtomicTransactionFactory.create_async(
        db,
        user_id=test_user.id,
        txn_date=date(2025, 6, 30),
        description="Package trace",
        amount=Decimal("1.00"),
        direction=TransactionDirection.IN,
        source_documents=[],
    )
    await anchored_reviewed_posting_inputs(db, user_id=test_user.id, transaction=disp_txn, intent=EconomicIntent.INCOME)
    fixture = _package_document(
        readiness_state="blocked",
        blocking_count=1,
        section_label="Anchored",
        lifecycle=PersonalReportPackageDocumentLifecycle.PREVIEW,
        snapshot_id=None,
        frozen_at=None,
    )
    (
        fixture.sections.balance_sheet.net_income,
        fixture.sections.balance_sheet.total_equity,
        fixture.sections.income_statement.total_income,
        fixture.sections.income_statement.total_expenses,
        fixture.sections.income_statement.net_income,
    ) = Decimal("100.00"), Decimal("0.00"), Decimal("100.00"), Decimal("0.00"), Decimal("100.00")
    ed = await db.get(TraceRecordRow, entry.decision_anchor_id)
    (
        fixture.sections.traceability_appendix.lines[0].ledger_anchor.identifiers,
        fixture.sections.traceability_appendix.lines[0].ledger_anchor.details,
    ) = (
        [f"journal_entry:{entry.id}"],
        [
            {
                "identifier": f"journal_entry:{entry.id}",
                "review_state": "current_authoritative_decision",
                "decision_id": str(entry.decision_anchor_id),
            }
        ],
    )
    orig_contrib = PackageAssembler._contributions

    class FaultEmitter(TraceEmitter):
        async def emit_many(self, records):
            await super().emit_many(records)
            raise RuntimeError("fault_after_package_trace_flush")

    monkeypatch.setattr("src.routers.reports.PackageAssembler", PackageAssembler)
    monkeypatch.setattr(
        "src.reporting.extension.package_document.derive_user_framework_policy_result",
        AsyncMock(return_value=fixture.framework_policy),
    )
    monkeypatch.setattr(PackageAssembler, "_sections", AsyncMock(return_value=fixture.sections))

    async def fixture_contributions(assembler, *args, **kwargs):
        return (
            *(await orig_contrib(assembler, *args, **kwargs)),
            PackageSectionContribution(
                contribution_type="statement_source",
                section_ids=("balance_sheet", "cash_flow", "traceability_appendix"),
                payload=SimpleNamespace(
                    statement_id=uuid4(),
                    source_result=SimpleNamespace(source_type=StatementSourceType.BANK, statement_currency="SGD"),
                    account_id=asset.id,
                ),
                state="authoritative",
                decision=TraceDecisionRef(
                    decision_id=entry.decision_anchor_id,
                    target=VersionedTraceRef(ed.target_kind, ed.target_id, ed.target_version),
                    assertion=VersionedTraceRef(ed.assertion_kind, ed.assertion_id, ed.assertion_version),
                ),
                input_refs=(f"account:{asset.id}", f"journal_entry:{entry.id}"),
                reason_code=None,
            ),
        )

    monkeypatch.setattr(PackageAssembler, "_contributions", fixture_contributions)
    monkeypatch.setattr(
        "src.reporting.extension.package_document.TraceEmitter", FaultEmitter
    ) if fault_after_trace_flush else None
    return disp_txn.id


async def test_package_generate_creates_draft_or_trusted_snapshot(
    db: AsyncSession, test_user: User, monkeypatch: pytest.MonkeyPatch
):
    await _patch_package_snapshot_inputs(monkeypatch, readiness_state="blocked", blocking_count=1)
    draft = await generate_personal_report_package_snapshot(RequestContext(db, test_user.id), request=_PKG_REQ)
    assert (
        draft.status,
        draft.framework_id,
        draft.currency,
        draft.readiness_state,
        draft.document.lifecycle,
        draft.document.readiness.state,
        draft.document.readiness.input_coverage.manifest_decision_count,
        draft.document.sections.traceability_appendix.section_id,
        draft.document.sections.balance_sheet.total_assets,
    ) == (
        "draft",
        PersonalReportingFrameworkId.US_GAAP_LIKE,
        "SGD",
        "blocked",
        PersonalReportPackageDocumentLifecycle.FROZEN,
        "blocked",
        1,
        "traceability_appendix",
        Decimal("100.00"),
    )
    await _install_trace_anchored_package_fixture(db, test_user, monkeypatch)
    trusted = await generate_personal_report_package_snapshot(RequestContext(db, test_user.id), request=_PKG_REQ)
    latest = (
        (
            await db.execute(
                select(ReportSnapshot).where(
                    ReportSnapshot.user_id == test_user.id,
                    ReportSnapshot.report_type == ReportType.PACKAGE,
                    ReportSnapshot.is_latest.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert (trusted.status, trusted.readiness_state, len(trusted.document.input_manifest), [r.id for r in latest]) == (
        "trusted",
        "ready",
        1,
        [trusted.id],
    ) and trusted.document.package_decision_id is not None


@pytest.mark.uc("UC-46")
async def test_export_snapshot_user_scoped_and_immutable(
    db: AsyncSession, test_user: User, monkeypatch: pytest.MonkeyPatch
):
    await _patch_package_snapshot_inputs(
        monkeypatch, readiness_state="ready", blocking_count=0, section_label="Frozen CSV"
    )
    snapshot = await generate_personal_report_package_snapshot(RequestContext(db, test_user.id), request=_PKG_REQ)
    other_id = (await UserFactory.create_async(db)).id
    db.add(
        ReportSnapshot(
            user_id=other_id,
            report_type=ReportType.PACKAGE,
            as_of_date=date(2025, 12, 31),
            start_date=date(2025, 1, 1),
            report_data={
                "status": "trusted",
                "framework_id": "personal_us_gaap_like",
                "currency": "SGD",
                "readiness_state": "ready",
                "payload": {"package_id": "personal-financial-report-package", "section_payloads": {}},
            },
            is_latest=True,
        )
    )
    await db.flush()
    await _patch_package_snapshot_inputs(
        monkeypatch, readiness_state="ready", blocking_count=0, section_label="Live Changed"
    )
    listed = await list_personal_report_package_snapshots(
        RequestContext(db, test_user.id), pagination=PaginationParams()
    )
    reopened = await get_personal_report_package_snapshot(snapshot_id=snapshot.id, ctx=RequestContext(db, test_user.id))
    assert [i.id for i in listed] == [snapshot.id] and reopened.document.sections.traceability_appendix.lines[
        0
    ].label == "Frozen CSV"
    with pytest.raises(DomainError) as exc_info:
        await get_personal_report_package_snapshot(snapshot_id=snapshot.id, ctx=RequestContext(db, other_id))
    assert (exc_info.value.status_code, exc_info.value.detail) == (404, "Package snapshot not found")

    json_resp, csv_resp = (
        await export_personal_report_package_snapshot(
            snapshot_id=snapshot.id, format=PackageSnapshotExportFormat.JSON, ctx=RequestContext(db, test_user.id)
        ),
        await export_personal_report_package_snapshot(
            snapshot_id=snapshot.id, format=PackageSnapshotExportFormat.CSV, ctx=RequestContext(db, test_user.id)
        ),
    )
    json_body, csv_body = (
        "".join([c async for c in json_resp.body_iterator]),
        "".join([c async for c in csv_resp.body_iterator]),
    )
    row = next(r for r in csv.DictReader(StringIO(csv_body)) if r["line_id"] == "notes.non_compliance_statement")
    assert (
        "Frozen CSV" in json_body
        and "Live Changed" not in json_body
        and '"schema_version": "2"' in json_body
        and '"document"' in json_body
        and "personal-report-package" in json_resp.headers["content-disposition"]
    )
    assert (
        csv_body.splitlines()[0].startswith("package_id,section_id,line_id,label")
        and "Frozen CSV" in csv_body
        and "source_document:stmt-1" in csv_body
        and "Live Changed" not in csv_body
        and (row["amount"], row["currency"]) == ("", "")
    )
