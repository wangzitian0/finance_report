"""Financial report CSV export endpoints."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, cast

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

import src.routers.reports as _pkg
from src.deps import ReadCtx
from src.extraction import resolve_cash_flow_custody_ids
from src.platform import ValidationFailedError
from src.reporting import (
    DEFAULT_INCLUDE_RESTRICTED,
    render_balance_sheet_csv,
    render_cash_flow_csv,
    render_income_statement_csv,
)
from src.schemas import PersonalReportingFrameworkId
from src.schemas.reporting import ExportFormat, ExportReportType
from src.schemas.streaming import ExportStreamMediaType

router = APIRouter()


@router.get(
    "/exports",
    responses={
        200: {
            "description": "Exported financial report CSV stream.",
            "content": {"text/csv": {}},
        }
    },
)
async def export_report(
    report_type: ExportReportType = Query(...),
    format: ExportFormat = Query(default=ExportFormat.CSV),
    as_of_date: date | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_restricted: bool = Query(default=DEFAULT_INCLUDE_RESTRICTED),
    framework_id: Annotated[PersonalReportingFrameworkId | None, Query()] = None,
    *,
    ctx: ReadCtx,
) -> StreamingResponse:
    """Export reports in CSV format."""
    db, user_id = ctx.db, ctx.user_id
    _ = format
    base_currency = await ctx.get_base_currency()
    target_currency = currency or base_currency
    if report_type == ExportReportType.BALANCE_SHEET:
        report_date = as_of_date or date.today()
        bs = cast(
            dict[str, Any],
            await _pkg.generate_balance_sheet(
                db,
                user_id,
                as_of_date=report_date,
                currency=target_currency,
                base_currency=base_currency,
                include_restricted=include_restricted,
            ),
        )
        csv_text, filename = render_balance_sheet_csv(bs), f"balance-sheet-{bs['as_of_date']}.csv"
    elif report_type == ExportReportType.INCOME_STATEMENT:
        if not start_date or not end_date:
            raise ValidationFailedError("start_date and end_date are required for income statement export")
        inc = cast(
            dict[str, Any],
            await _pkg.generate_income_statement(
                db,
                user_id,
                start_date=start_date,
                end_date=end_date,
                currency=target_currency,
                base_currency=base_currency,
            ),
        )
        csv_text, filename = render_income_statement_csv(inc), f"income-statement-{start_date}-to-{end_date}.csv"
    elif report_type == ExportReportType.CASH_FLOW:
        if not start_date or not end_date:
            raise ValidationFailedError("start_date and end_date are required for cash flow export")
        custody_ids = await resolve_cash_flow_custody_ids(db, user_id=user_id, as_of=end_date)
        cf = cast(
            dict[str, Any],
            await _pkg.generate_cash_flow(
                db,
                user_id,
                start_date=start_date,
                end_date=end_date,
                currency=target_currency,
                cash_account_ids=custody_ids,
                framework_id=framework_id,
            ),
        )
        csv_text, filename = render_cash_flow_csv(cf), f"cash-flow-{start_date}-to-{end_date}.csv"
    else:
        raise ValidationFailedError("Unsupported report type")

    return _pkg._stream_envelope_text(csv_text, ExportStreamMediaType.CSV, filename)
