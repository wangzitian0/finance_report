"""Pure helpers for personal report-package snapshot assembly & export."""

from __future__ import annotations

import csv
import hashlib
import json
import zipfile
from datetime import date, timedelta
from io import BytesIO, StringIO
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money.currency import normalize_currency_code
from src.platform.base.errors import DomainError
from src.reporting.extension.report_csv import (
    render_balance_sheet_csv,
    render_cash_flow_csv,
    render_income_statement_csv,
)
from src.reporting.orm import ReportSnapshot, ReportType
from src.reporting.base.package_types import (
    PersonalReportPackageDocument,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageDocumentV2,
    PersonalReportPackageSnapshotResponse,
    PersonalReportPackageSnapshotStatus,
    PersonalReportPackageSnapshotSummary,
    PersonalReportPackageTraceabilityLine,
    StoredPackageDocument,
)
from src.reporting.base.types import PersonalReportingFrameworkId


_STORED_DOCUMENT: TypeAdapter[PersonalReportPackageDocument | PersonalReportPackageDocumentV2] = TypeAdapter(
    StoredPackageDocument
)


class PackageDocumentVersionError(DomainError):
    """A persisted snapshot cannot be reopened through the current document contract."""


def package_dates(
    *, start_date: date | None, end_date: date | None, as_of_date: date | None
) -> tuple[date, date, date]:
    report_end = end_date or as_of_date or date.today()
    return start_date or report_end - timedelta(days=365), report_end, as_of_date or report_end


def package_currency(currency: str | None, *, default_currency: str = "SGD") -> str:
    return normalize_currency_code(currency or default_currency)


def package_snapshot_summary(
    snapshot: ReportSnapshot, *, default_currency: str = "SGD"
) -> PersonalReportPackageSnapshotSummary:
    try:
        doc = package_snapshot_document(snapshot)
    except PackageDocumentVersionError:
        data = snapshot.report_data
        # Version 2 and later keep the framework and currency under ``context``; version 1 did not.
        context = data.get("context")
        stored = {**data, **context} if isinstance(context, dict) else data
        return PersonalReportPackageSnapshotSummary(
            id=snapshot.id,
            package_id=str(data.get("package_id") or "personal-financial-report-package"),
            status=PersonalReportPackageSnapshotStatus.LEGACY_UNPROVEN,
            framework_id=PersonalReportingFrameworkId(
                stored.get("framework_id") or PersonalReportingFrameworkId.US_GAAP_LIKE.value
            ),
            start_date=snapshot.start_date or snapshot.as_of_date,
            end_date=snapshot.as_of_date,
            as_of_date=snapshot.as_of_date,
            currency=str(stored.get("currency") or default_currency).upper(),
            readiness_state="legacy_unproven",
            is_latest=snapshot.is_latest,
            created_at=snapshot.created_at,
        )
    ctx = doc.context
    return PersonalReportPackageSnapshotSummary(
        id=snapshot.id,
        package_id=doc.package_id,
        status=doc.status,
        framework_id=ctx.framework_id,
        start_date=ctx.start_date,
        end_date=ctx.end_date,
        as_of_date=ctx.as_of_date,
        currency=ctx.currency,
        readiness_state=doc.readiness.state.value,
        is_latest=snapshot.is_latest,
        created_at=snapshot.created_at,
    )


def package_snapshot_document(
    snapshot: ReportSnapshot,
) -> PersonalReportPackageDocument | PersonalReportPackageDocumentV2:
    try:
        doc = _STORED_DOCUMENT.validate_python(snapshot.report_data)
    except ValidationError as exc:
        raise PackageDocumentVersionError("This package snapshot predates document schema version 2") from exc
    if doc.lifecycle is not PersonalReportPackageDocumentLifecycle.FROZEN:
        raise PackageDocumentVersionError("Saved package snapshot is not a frozen document")
    if doc.snapshot_id != snapshot.id:
        raise PackageDocumentVersionError("Saved package document identity does not match its snapshot")
    return doc


def package_snapshot_response(snapshot: ReportSnapshot) -> PersonalReportPackageSnapshotResponse:
    return PersonalReportPackageSnapshotResponse(
        **package_snapshot_summary(snapshot).model_dump(), document=package_snapshot_document(snapshot)
    )


def resolve_payload_field(payload: dict[str, Any], path: str | None) -> Any:
    if not path:
        return ""
    cur: Any = payload
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return ""
        cur = cur[part]
    return cur


def _frozen_policy_cells(document: PersonalReportPackageDocumentV2) -> list[str]:
    """The three policy columns that the export contract of a version 2 package names."""
    policy = document.framework_policy
    anchors = {
        f"{anchor.anchor_type}:{anchor.source_id}"
        for item in (*policy.decisions, *policy.gaps)
        for anchor in item.evidence_anchors
        if anchor.anchor_type and anchor.source_id
    }
    return [policy.result_id, policy.matrix_version, "|".join(sorted(anchors))]


def _line_evidence_references(line: PersonalReportPackageTraceabilityLine) -> str:
    return "|".join(sorted({*line.source_anchor.identifiers, *line.ledger_anchor.identifiers}))


def package_snapshot_input_decision_references(
    document: PersonalReportPackageDocument | PersonalReportPackageDocumentV2,
) -> str:
    return "|".join(sorted(f"{i.decision_id}@{ref}" for i in document.input_manifest for ref in i.input_refs))


def package_snapshot_csv(snapshot: PersonalReportPackageSnapshotResponse) -> str:
    output = StringIO()
    writer = csv.writer(output)
    doc = snapshot.document
    section_payloads = doc.sections.model_dump(mode="json")
    frozen_policy_cells = _frozen_policy_cells(doc) if isinstance(doc, PersonalReportPackageDocumentV2) else None
    in_refs = package_snapshot_input_decision_references(doc)
    # The header is the one that the document froze, and the rows below follow its schema version.
    writer.writerow(doc.contract.export_contract.csv_columns)
    for line in doc.sections.traceability_appendix.lines:
        sp = section_payloads.get(line.section_id, {})
        currency = resolve_payload_field(sp, line.currency_field) or snapshot.currency if line.currency_field else ""
        writer.writerow(
            [
                snapshot.package_id,
                line.section_id,
                line.line_id,
                line.label,
                resolve_payload_field(sp, line.amount_field),
                currency,
                line.source_state,
                snapshot.framework_id.value,
                *(frozen_policy_cells or [_line_evidence_references(line)]),
                in_refs,
            ]
        )
    return output.getvalue()


def package_snapshot_zip(snapshot: PersonalReportPackageSnapshotResponse) -> bytes:
    """Build a ZIP archive and SHA-256 manifest for a personal report package snapshot."""
    sections = snapshot.document.sections
    files_data = [
        ("balance_sheet.csv", render_balance_sheet_csv(sections.balance_sheet)),
        ("income_statement.csv", render_income_statement_csv(sections.income_statement)),
        ("cash_flow.csv", render_cash_flow_csv(sections.cash_flow)),
    ]
    file_entries = []
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for filename, content in files_data:
            data = content.encode("utf-8")
            zf.writestr(filename, data)
            file_entries.append(
                {"filename": filename, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
            )
        manifest = {
            "package_id": str(snapshot.id),
            "reporting_currency": snapshot.currency,
            "as_of_date": str(snapshot.as_of_date),
            "tax_year": snapshot.as_of_date.year,
            "status": snapshot.status.value,
            "readiness": snapshot.document.readiness.state.value,
            "blockers": [b.model_dump(mode="json") for b in snapshot.document.readiness.blockers],
            "files": file_entries,
        }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"))
    return buffer.getvalue()


async def list_package_snapshots(
    db: AsyncSession,
    *,
    user_id: UUID,
    limit: int,
    offset: int,
) -> list[ReportSnapshot]:
    """List saved personal report package snapshots for ``user_id`` ordered newest first."""
    return list(
        (
            await db.execute(
                select(ReportSnapshot)
                .where(ReportSnapshot.user_id == user_id, ReportSnapshot.report_type == ReportType.PACKAGE)
                .order_by(ReportSnapshot.created_at.desc(), ReportSnapshot.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )


async def get_package_snapshot_by_id(
    db: AsyncSession,
    *,
    user_id: UUID,
    snapshot_id: UUID,
) -> ReportSnapshot | None:
    """Return one saved personal report package snapshot owned by ``user_id``."""
    return await db.scalar(
        select(ReportSnapshot).where(
            ReportSnapshot.id == snapshot_id,
            ReportSnapshot.user_id == user_id,
            ReportSnapshot.report_type == ReportType.PACKAGE,
        )
    )
