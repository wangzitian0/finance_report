"""Financial reporting statement, lineage, and net-worth endpoints."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Query

import src.routers.reports as _pkg
from src.deps import Pagination, ReadCtx
from src.extraction import resolve_cash_flow_custody_ids
from src.ledger import AccountType
from src.platform import ResourceNotFoundError
from src.pricing import list_available_fx_currencies
from src.reporting import (
    DEFAULT_INCLUDE_RESTRICTED,
    CashFlowLineEventsPage,
    CashFlowPreview,
    EquationDiagnosticResult,
    cash_flow_line_events_page,
    cash_flow_period,
    cash_flow_preview,
    get_account_lineage,
    get_net_worth_allocation_schedule,
    get_net_worth_timeseries,
    report_coverage as _report_coverage,
)
from src.schemas import (
    AccountLineageResponse,
    BalanceSheetResponse,
    IncomeStatementResponse,
    NetWorthAllocationResponse,
    NetWorthGranularity,
    NetWorthTimeSeriesResponse,
    PersonalDataQualityHealthResponse,
)
from src.schemas.reporting import ReportCoverageResponse

router = APIRouter()


@router.get("/currencies", response_model=list[str])
async def get_available_currencies(*, ctx: ReadCtx) -> list[str]:
    """Get list of currencies with FX data available."""
    base_currency = await ctx.get_base_currency()
    currencies = await list_available_fx_currencies(ctx.db)
    return currencies if base_currency in currencies else [base_currency, *currencies]


@router.get("/coverage", response_model=ReportCoverageResponse)
async def report_coverage(
    as_of_date: date | None = Query(default=None),
    *,
    ctx: ReadCtx,
) -> ReportCoverageResponse:
    """Return the earliest date covered across authoritative custody accounts."""
    resolved = as_of_date or date.today()
    coverage = await _report_coverage(ctx.db, user_id=ctx.user_id, as_of=resolved)
    return ReportCoverageResponse(
        as_of_date=resolved,
        coverage_start=coverage.start,
        earliest_start=coverage.earliest_start,
        limiting_accounts=list(coverage.limiting_account_names),
        latest_statement_end=coverage.latest_statement_end,
    )


@router.get("/balance-sheet", response_model=BalanceSheetResponse)
async def balance_sheet(
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_restricted: bool = Query(default=DEFAULT_INCLUDE_RESTRICTED),
    *,
    ctx: ReadCtx,
) -> BalanceSheetResponse:
    """Get balance sheet as of date."""
    report_date = as_of_date or date.today()
    report = await _pkg._run_report(
        ctx,
        currency=currency,
        end_date=report_date,
        label="Balance sheet generation",
        build=lambda tc, bc: _pkg.generate_balance_sheet(
            ctx.db,
            ctx.user_id,
            as_of_date=report_date,
            currency=tc,
            base_currency=bc,
            include_restricted=include_restricted,
        ),
    )
    return BalanceSheetResponse.model_validate(report)


@router.get("/balance-sheet/diagnostics", response_model=EquationDiagnosticResult)
async def balance_sheet_diagnostics(
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_restricted: bool = Query(default=DEFAULT_INCLUDE_RESTRICTED),
    *,
    ctx: ReadCtx,
) -> EquationDiagnosticResult:
    """Diagnose accounting equation out-of-balance root cause."""
    report_date = as_of_date or date.today()
    return await _pkg._run_report(
        ctx,
        currency=currency,
        end_date=report_date,
        label="Balance sheet diagnostics",
        build=lambda tc, bc: _pkg.run_balance_sheet_diagnostics(
            ctx.db,
            ctx.user_id,
            as_of_date=report_date,
            currency=tc,
            base_currency=bc,
            include_restricted=include_restricted,
        ),
    )


@router.get("/data-quality", response_model=PersonalDataQualityHealthResponse)
async def get_data_quality_health(
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    *,
    ctx: ReadCtx,
) -> PersonalDataQualityHealthResponse:
    """Return personal financial data quality, invariants, timeline, and action items."""
    report_date = as_of_date or date.today()
    return await _pkg._run_report(
        ctx,
        currency=currency,
        end_date=report_date,
        label="Data quality evaluation",
        build=lambda tc, bc: _pkg.compute_personal_data_quality(
            ctx.db, ctx.user_id, as_of_date=report_date, currency=tc, base_currency=bc
        ),
    )


@router.get("/account-lineage", response_model=AccountLineageResponse)
async def account_lineage(
    account_id: UUID = Query(...),
    as_of_date: date | None = Query(default=None),
    start_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    *,
    ctx: ReadCtx,
) -> AccountLineageResponse:
    """List the journal lines contributing to one account's report balance."""
    report_date = as_of_date or date.today()
    report = await get_account_lineage(
        ctx.db, ctx.user_id, account_id, as_of_date=report_date, start_date=start_date, currency=currency
    )
    return AccountLineageResponse.model_validate(report)


@router.get("/income-statement", response_model=IncomeStatementResponse)
async def income_statement(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    tags: list[str] | None = Query(default=None, alias="tags"),
    account_type: AccountType | None = Query(default=None, alias="account_type"),
    *,
    ctx: ReadCtx,
) -> IncomeStatementResponse:
    """Get income statement for a period with optional filtering."""
    resolved_end = end_date or date.today()
    resolved_start = start_date or date(resolved_end.year, 1, 1)
    report = await _pkg._run_report(
        ctx,
        currency=currency,
        end_date=resolved_end,
        label="Income statement generation",
        build=lambda tc, bc: _pkg.generate_income_statement(
            ctx.db,
            ctx.user_id,
            start_date=resolved_start,
            end_date=resolved_end,
            currency=tc,
            base_currency=bc,
            tags=tags,
            account_type=account_type,
        ),
    )
    return IncomeStatementResponse.model_validate(report)


@router.get("/cash-flow", response_model=CashFlowPreview)
async def cash_flow(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    *,
    ctx: ReadCtx,
) -> CashFlowPreview:
    """Get bounded cash-flow statement."""
    db, user_id = ctx.db, ctx.user_id
    start, end = cash_flow_period(start_date, end_date)

    async def _build(tc: str, _bc: str):
        custody = await resolve_cash_flow_custody_ids(db, user_id=user_id, as_of=end)
        return await _pkg.generate_cash_flow(
            db, user_id, start_date=start, end_date=end, currency=tc, cash_account_ids=custody
        )

    report = await _pkg._run_report(ctx, currency=currency, end_date=end, label="Cash flow generation", build=_build)
    return CashFlowPreview.model_validate(cash_flow_preview(report))


@router.get("/cash-flow/line-events", response_model=CashFlowLineEventsPage)
async def list_cash_flow_line_events(
    line_id: str = Query(min_length=1, max_length=64, description="A line_id of GET /reports/cash-flow"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    *,
    ctx: ReadCtx,
    pagination: Pagination,
) -> CashFlowLineEventsPage:
    """Return one page of lineage records for a cash-flow line."""
    db, user_id = ctx.db, ctx.user_id
    start, end = cash_flow_period(start_date, end_date)

    async def _build(tc: str, _bc: str):
        custody = await resolve_cash_flow_custody_ids(db, user_id=user_id, as_of=end)
        return await cash_flow_line_events_page(
            db,
            user_id,
            line_id=line_id,
            start_date=start,
            end_date=end,
            currency=tc,
            cash_account_ids=custody,
            limit=pagination.limit,
            offset=pagination.offset,
        )

    paged = await _pkg._run_report(ctx, currency=currency, end_date=end, label="Cash flow line events", build=_build)
    if paged is None:
        raise ResourceNotFoundError("Cash-flow line not found")
    events, total = paged
    return CashFlowLineEventsPage.model_validate(
        {
            "line_id": line_id,
            "total": total,
            "limit": pagination.limit,
            "offset": pagination.offset,
            "events": list(events),
        }
    )


@router.get("/net-worth/timeseries", response_model=NetWorthTimeSeriesResponse)
async def net_worth_timeseries(
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
    granularity: NetWorthGranularity = Query(default=NetWorthGranularity.MONTHLY),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_restricted: bool = Query(default=DEFAULT_INCLUDE_RESTRICTED),
    *,
    ctx: ReadCtx,
) -> NetWorthTimeSeriesResponse:
    """Get daily or monthly net worth time-series."""
    report = await _pkg._run_report(
        ctx,
        currency=currency,
        end_date=to_date,
        label="Net worth time-series generation",
        build=lambda tc, _bc: get_net_worth_timeseries(
            ctx.db,
            ctx.user_id,
            start_date=from_date,
            end_date=to_date,
            granularity=granularity.value,
            currency=tc,
            include_restricted=include_restricted,
        ),
    )
    return NetWorthTimeSeriesResponse.model_validate(report)


@router.get("/net-worth/allocation", response_model=NetWorthAllocationResponse)
async def net_worth_allocation(
    as_of_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_restricted: bool = Query(default=DEFAULT_INCLUDE_RESTRICTED),
    *,
    ctx: ReadCtx,
) -> NetWorthAllocationResponse:
    """Get signed net-worth allocation grouped by asset class, liquidity, and source currency."""
    report_date = as_of_date or date.today()
    report = await _pkg._run_report(
        ctx,
        currency=currency,
        end_date=report_date,
        label="Net worth allocation generation",
        build=lambda tc, bc: get_net_worth_allocation_schedule(
            ctx.db,
            ctx.user_id,
            as_of_date=report_date,
            currency=tc,
            base_currency=bc,
            include_restricted=include_restricted,
        ),
    )
    return NetWorthAllocationResponse.model_validate(report)
