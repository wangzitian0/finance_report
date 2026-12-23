"""Personal report package preview and snapshot endpoints."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

import src.routers.reports as _pkg
from src.deps import Ctx, Pagination, ReadCtx, RequestContext
from src.platform import ResourceNotFoundError, ValidationFailedError
from src.reporting import (
    PACKAGE_INCLUDE_RESTRICTED,
    ReportingSnapshotService,
    ReportType as SnapshotReportType,
    get_package_snapshot_by_id,
    list_package_snapshots,
    package_currency as _package_currency,
    package_dates as _package_dates,
    package_preview,
    package_snapshot_csv as _package_snapshot_csv,
    package_snapshot_response as _package_snapshot_response,
    package_snapshot_summary as _package_snapshot_summary,
    package_snapshot_zip as _package_snapshot_zip,
)
from src.schemas import (
    PersonalReportingFrameworkId,
    PersonalReportPackageDocumentLifecycle,
    PersonalReportPackageGenerateRequest,
    PersonalReportPackageLineDetailsPage,
    PersonalReportPackageManifestEntriesPage,
    PersonalReportPackagePreview,
    PersonalReportPackageSnapshotResponse,
    PersonalReportPackageSnapshotSummary,
    PersonalReportPackageTraceabilityAnchorName,
)
from src.schemas.reporting import PackageSnapshotExportFormat, PersonalReportPackagePolicyDecisionsPage
from src.schemas.streaming import ExportStreamMediaType

router = APIRouter()


async def _package_period(
    ctx: RequestContext,
    *,
    start_date: date | None,
    end_date: date | None,
    as_of_date: date | None,
    currency: str | None,
) -> tuple[date, date, date, str]:
    report_start, report_end, report_as_of = _package_dates(
        start_date=start_date, end_date=end_date, as_of_date=as_of_date
    )
    if report_start > report_end:
        raise ValidationFailedError("start_date must be before end_date")
    target_currency = _package_currency(currency or await ctx.get_base_currency())
    return report_start, report_end, report_as_of, target_currency


@router.get("/package", response_model=PersonalReportPackagePreview)
async def preview_personal_report_package(
    framework_id: PersonalReportingFrameworkId | None = Query(
        default=None, description="Omit to use the reporting standard of the user settings."
    ),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_restricted: bool = Query(default=PACKAGE_INCLUDE_RESTRICTED),
    *,
    ctx: ReadCtx,
) -> PersonalReportPackagePreview:
    """Build the typed preview document without persisting a snapshot."""
    report_start, report_end, report_as_of, target_currency = await _package_period(
        ctx, start_date=start_date, end_date=end_date, as_of_date=as_of_date, currency=currency
    )
    document = await _pkg.PackageAssembler().assemble(
        ctx.db,
        user_id=ctx.user_id,
        framework_id=framework_id or await ctx.get_reporting_standard(),
        start_date=report_start,
        end_date=report_end,
        as_of_date=report_as_of,
        currency=target_currency,
        base_currency=await ctx.get_base_currency(),
        include_restricted=include_restricted,
    )
    return package_preview(document)


@router.get("/package/line-details", response_model=PersonalReportPackageLineDetailsPage)
async def list_personal_report_package_line_details(
    line_id: str = Query(
        min_length=1, max_length=128, description="Traceability line, for example balance_sheet.total_assets"
    ),
    anchor: PersonalReportPackageTraceabilityAnchorName = Query(description="The anchor of the line"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    *,
    ctx: ReadCtx,
    pagination: Pagination,
) -> PersonalReportPackageLineDetailsPage:
    """Return one page of traceability line anchor details."""
    report_start, report_end, report_as_of, target_currency = await _package_period(
        ctx, start_date=start_date, end_date=end_date, as_of_date=as_of_date, currency=currency
    )
    paged = await _pkg.PackageAssembler().line_details_page(
        ctx.db,
        user_id=ctx.user_id,
        start_date=report_start,
        end_date=report_end,
        as_of_date=report_as_of,
        currency=target_currency,
        base_currency=await ctx.get_base_currency(),
        line_id=line_id,
        anchor=anchor,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    if paged is None:
        raise ResourceNotFoundError("Traceability line not found")
    details, total = paged
    return PersonalReportPackageLineDetailsPage.model_validate(
        {
            "line_id": line_id,
            "anchor": anchor,
            "total": total,
            "limit": pagination.limit,
            "offset": pagination.offset,
            "details": details,
        }
    )


@router.get("/package/manifest-entries", response_model=PersonalReportPackageManifestEntriesPage)
async def list_personal_report_package_manifest_entries(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    *,
    ctx: ReadCtx,
    pagination: Pagination,
) -> PersonalReportPackageManifestEntriesPage:
    """Return one page of the preview input manifest."""
    report_start, report_end, report_as_of, target_currency = await _package_period(
        ctx, start_date=start_date, end_date=end_date, as_of_date=as_of_date, currency=currency
    )
    entries, total = await _pkg.PackageAssembler().manifest_entries_page(
        ctx.db,
        user_id=ctx.user_id,
        start_date=report_start,
        end_date=report_end,
        as_of_date=report_as_of,
        currency=target_currency,
        limit=pagination.limit,
        offset=pagination.offset,
        base_currency=await ctx.get_base_currency(),
    )
    return PersonalReportPackageManifestEntriesPage(
        entries=entries,
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/package/policy-decisions", response_model=PersonalReportPackagePolicyDecisionsPage)
async def list_personal_report_package_policy_decisions(
    framework_id: PersonalReportingFrameworkId | None = Query(
        default=None, description="Omit to use the reporting standard of the user settings."
    ),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    as_of_date: date | None = Query(default=None),
    *,
    ctx: ReadCtx,
    pagination: Pagination,
) -> PersonalReportPackagePolicyDecisionsPage:
    """Return one page of the preview framework policy decisions."""
    report_start, report_end, report_as_of, _ = await _package_period(
        ctx, start_date=start_date, end_date=end_date, as_of_date=as_of_date, currency=None
    )
    decisions, total = await _pkg.PackageAssembler().policy_decisions_page(
        ctx.db,
        user_id=ctx.user_id,
        framework_id=framework_id or await ctx.get_reporting_standard(),
        start_date=report_start,
        end_date=report_end,
        as_of_date=report_as_of,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PersonalReportPackagePolicyDecisionsPage(
        decisions=decisions,
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.post("/package/snapshots", response_model=PersonalReportPackageSnapshotResponse)
async def generate_personal_report_package_snapshot(
    ctx: Ctx,
    request: PersonalReportPackageGenerateRequest,
) -> PersonalReportPackageSnapshotResponse:
    """Generate and persist an immutable personal report package snapshot."""
    db, user_id = ctx.db, ctx.user_id
    report_start, report_end, report_as_of = _package_dates(
        start_date=request.start_date, end_date=request.end_date, as_of_date=request.as_of_date
    )
    base_currency = await ctx.get_base_currency()
    framework_id = request.framework_id or await ctx.get_reporting_standard()
    target_currency = _package_currency(request.currency or base_currency)
    snapshot_id = uuid4()
    frozen_at = datetime.now(UTC)
    document = await _pkg.PackageAssembler().assemble(
        db=db,
        user_id=user_id,
        framework_id=framework_id,
        start_date=report_start,
        end_date=report_end,
        as_of_date=report_as_of,
        currency=target_currency,
        base_currency=base_currency,
        include_restricted=PACKAGE_INCLUDE_RESTRICTED
        if request.include_restricted is None
        else request.include_restricted,
        lifecycle=PersonalReportPackageDocumentLifecycle.FROZEN,
        snapshot_id=snapshot_id,
        frozen_at=frozen_at,
    )
    snapshot = await ReportingSnapshotService().create_snapshot(
        db,
        user_id=user_id,
        report_type=SnapshotReportType.PACKAGE,
        start_date=report_start,
        as_of_date=report_as_of,
        report_data=document.model_dump(mode="json"),
        snapshot_id=snapshot_id,
    )
    _pkg._track_analytics("report_generated", {"framework_id": framework_id.value, "currency": target_currency})
    return _package_snapshot_response(snapshot)


@router.get("/package/snapshots", response_model=list[PersonalReportPackageSnapshotSummary])
async def list_personal_report_package_snapshots(
    ctx: ReadCtx, pagination: Pagination
) -> list[PersonalReportPackageSnapshotSummary]:
    """List saved personal report package snapshots for the current user."""
    rows = await list_package_snapshots(
        ctx.db,
        user_id=ctx.user_id,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    default_currency = await ctx.get_base_currency()
    return [_package_snapshot_summary(s, default_currency=default_currency) for s in rows]


@router.get("/package/snapshots/{snapshot_id}", response_model=PersonalReportPackageSnapshotResponse)
async def get_personal_report_package_snapshot(
    snapshot_id: UUID, ctx: ReadCtx
) -> PersonalReportPackageSnapshotResponse:
    """Return one saved package snapshot without recalculating live report data."""
    snapshot = await get_package_snapshot_by_id(ctx.db, user_id=ctx.user_id, snapshot_id=snapshot_id)
    if snapshot is None:
        raise ResourceNotFoundError("Package snapshot not found")
    return _package_snapshot_response(snapshot)


@router.get(
    "/package/snapshots/{snapshot_id}/exports",
    responses={
        200: {
            "description": "Exported personal report package snapshot.",
            "content": {"text/csv": {}, "application/json": {}, "application/zip": {}},
        }
    },
)
async def export_personal_report_package_snapshot(
    snapshot_id: UUID,
    ctx: ReadCtx,
    format: PackageSnapshotExportFormat = Query(default=PackageSnapshotExportFormat.CSV),
) -> StreamingResponse:
    """Export a saved package snapshot as JSON, CSV, or ZIP."""
    snapshot = await get_personal_report_package_snapshot(snapshot_id=snapshot_id, ctx=ctx)
    stem = f"personal-report-package-{snapshot.framework_id.value}-{snapshot.as_of_date}-{snapshot.id}"
    if format == PackageSnapshotExportFormat.ZIP:
        return _pkg._zip_streaming_response(_package_snapshot_zip(snapshot), f"{stem}.zip")
    if format == PackageSnapshotExportFormat.JSON:
        return _pkg._stream_envelope_text(
            json.dumps(snapshot.model_dump(mode="json"), sort_keys=True), ExportStreamMediaType.JSON, f"{stem}.json"
        )
    return _pkg._stream_envelope_text(_package_snapshot_csv(snapshot), ExportStreamMediaType.CSV, f"{stem}.csv")
