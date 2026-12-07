"""Financial reporting API router package."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
from io import BytesIO, StringIO
from typing import TypeVar

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from src.deps import RequestContext
from src.observability import get_logger, track as _track_analytics
from src.reporting import (
    PackageAssembler,
    ReportError,
    compute_personal_data_quality,
    generate_balance_sheet,
    generate_cash_flow,
    generate_income_statement,
    get_net_worth_allocation_schedule,
    get_net_worth_timeseries,
    run_balance_sheet_diagnostics,
)
from src.schemas.reporting import ExportFormat, ExportReportType, PackageSnapshotExportFormat
from src.schemas.streaming import ExportStreamEnvelope, ExportStreamMediaType

logger = get_logger(__name__)

_ReportT = TypeVar("_ReportT")


async def _run_report(  # noqa: UP047
    ctx: RequestContext,
    *,
    currency: str | None,
    end_date: date,
    label: str,
    build: Callable[[str, str], Awaitable[_ReportT]],
) -> _ReportT:
    base_currency = await ctx.get_base_currency()
    target_currency = currency or base_currency
    try:
        return await build(target_currency, base_currency)
    except ReportError as exc:
        logger.warning(f"{label} failed", end_date=str(end_date), currency=target_currency, error=str(exc))
        raise


def _zip_streaming_response(zip_bytes: bytes, filename: str) -> StreamingResponse:
    return StreamingResponse(
        BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Content-Length": str(len(zip_bytes))},
    )


def _stream_envelope_text(content: str, media_type: ExportStreamMediaType, filename: str) -> StreamingResponse:
    envelope = ExportStreamEnvelope(media_type=media_type, filename=filename)
    return StreamingResponse(StringIO(content), media_type=envelope.media_type.value, headers=envelope.to_headers())


from src.routers.reports import exports, financials, package  # noqa: E402
from src.routers.reports.exports import export_report  # noqa: E402
from src.routers.reports.financials import (  # noqa: E402
    account_lineage,
    balance_sheet,
    balance_sheet_diagnostics,
    cash_flow,
    get_available_currencies,
    get_data_quality_health,
    income_statement,
    list_cash_flow_line_events,
    net_worth_allocation,
    net_worth_timeseries,
    report_coverage,
)
from src.routers.reports.package import (  # noqa: E402
    _package_period,
    export_personal_report_package_snapshot,
    generate_personal_report_package_snapshot,
    get_personal_report_package_snapshot,
    list_personal_report_package_line_details,
    list_personal_report_package_manifest_entries,
    list_personal_report_package_policy_decisions,
    list_personal_report_package_snapshots,
    preview_personal_report_package,
)

router = APIRouter(prefix="/reports", tags=["reports"])
router.include_router(financials.router)
router.include_router(package.router)
router.include_router(exports.router)

__all__ = [
    "ExportFormat",
    "ExportReportType",
    "PackageAssembler",
    "PackageSnapshotExportFormat",
    "_package_period",
    "_run_report",
    "_stream_envelope_text",
    "_track_analytics",
    "_zip_streaming_response",
    "account_lineage",
    "balance_sheet",
    "balance_sheet_diagnostics",
    "cash_flow",
    "compute_personal_data_quality",
    "export_personal_report_package_snapshot",
    "export_report",
    "exports",
    "financials",
    "generate_balance_sheet",
    "generate_cash_flow",
    "generate_income_statement",
    "generate_personal_report_package_snapshot",
    "get_available_currencies",
    "get_data_quality_health",
    "get_net_worth_allocation_schedule",
    "get_net_worth_timeseries",
    "get_personal_report_package_snapshot",
    "income_statement",
    "list_cash_flow_line_events",
    "list_personal_report_package_line_details",
    "list_personal_report_package_manifest_entries",
    "list_personal_report_package_policy_decisions",
    "list_personal_report_package_snapshots",
    "logger",
    "net_worth_allocation",
    "net_worth_timeseries",
    "package",
    "preview_personal_report_package",
    "report_coverage",
    "router",
    "run_balance_sheet_diagnostics",
]
