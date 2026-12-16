"""Portfolio management API router."""

from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Query, status
from src.audit import normalize_currency_code, to_money
from src.composition import refresh_market_data_for_brokerage_import
from src.database import get_session_maker
from src.deps import Ctx, CurrentUserId, ReadCtx
from src.extraction import (
    execute_statement_brokerage_import,
    log_brokerage_import_failure,
    prepare_statement_brokerage_import,
    record_brokerage_import_failure,
)
from src.identity import get_effective_base_currency
from src.observability import get_logger
from src.platform import PreconditionFailedError, ResourceNotFoundError
from src.pricing import get_exchange_rate
from src.portfolio import (
    AssetNotFoundError,
    BrokeragePositionImportService,
    InvestmentAccountingService,
    PortfolioNotFoundError,
    PositionService,
    build_investment_performance_report_schedule,
    get_asset_class_allocation as asset_class_allocation_breakdowns,
    get_geography_allocation as geography_allocation_breakdowns,
    get_sector_allocation as sector_allocation_breakdowns,
    import_payload_brokerage_positions,
    portfolio_service,
)
from src.schemas.portfolio import (
    AllocationBreakdownResponse,
    BrokerageImportRequest,
    BrokerageImportResponse,
    CostBasisMethodUpdateRequest,
    CostBasisMethodUpdateResponse,
    DividendCreateRequest,
    DividendEventResponse,
    HoldingsListResponse,
    InvestmentPerformanceReportScheduleResponse,
    PortfolioSummaryDashboardResponse,
    RealizedLotResponse,
    TradeCreateRequest,
    TradeRecordResponse,
)

router = APIRouter(prefix="/portfolio", tags=["portfolio"])
logger = get_logger(__name__)

_DEFAULT_LIST_LIMIT = 100
_MAX_LIST_LIMIT = 500

_position_service = PositionService()
_brokerage_import_service = BrokeragePositionImportService(position_reconciler=_position_service.reconcile_positions)
_investment_accounting_service = InvestmentAccountingService()


def _dividend_response(dividend, *, journal_entry_id: UUID | None = None) -> DividendEventResponse:
    return DividendEventResponse(
        id=dividend.id,
        ex_date=dividend.payment_date,
        pay_date=dividend.payment_date,
        amount=dividend.amount,
        currency=dividend.currency,
        reinvested=False,
        journal_entry_id=journal_entry_id
        if journal_entry_id is not None
        else getattr(dividend, "journal_entry_id", None),
    )


async def _allocation_response(
    fn,
    *,
    ctx: ReadCtx,
    as_of_date: date | None,
    limit: int,
    offset: int,
) -> list[AllocationBreakdownResponse]:
    breakdowns = await fn(
        db=ctx.db,
        user_id=ctx.user_id,
        as_of_date=as_of_date or date.today(),
        base_currency=await ctx.get_base_currency(),
        limit=limit,
        offset=offset,
    )
    return [AllocationBreakdownResponse(**b.to_dict()) for b in breakdowns]


@router.post("/brokerage-imports", response_model=BrokerageImportResponse, status_code=status.HTTP_200_OK)
async def import_brokerage_positions(
    request: BrokerageImportRequest,
    *,
    user_id: CurrentUserId,
) -> BrokerageImportResponse:
    """Import parsed brokerage holdings from a statement or payload into AtomicPosition and ManagedPosition."""
    maker = get_session_maker()
    if request.statement_id is not None:
        prepared = None
        try:
            async with maker() as write_db, write_db.begin():
                prepared = await prepare_statement_brokerage_import(
                    write_db,
                    statement_id=request.statement_id,
                    user_id=user_id,
                )
                logger.info(
                    "statement.brokerage_import.started",
                    audit_event="statement.brokerage_import.started",
                    request_id=prepared.request_id,
                    statement_id=str(prepared.statement_id),
                    phase="brokerage_import_started",
                    broker=prepared.statement.institution,
                    parsed_positions=prepared.parsed_transactions_count,
                )
                import_result = await execute_statement_brokerage_import(
                    write_db,
                    statement=prepared.statement,
                    user_id=user_id,
                    payload=prepared.payload,
                    source_filename=prepared.source_filename,
                    source_document_id=prepared.source_document_id,
                    import_service=_brokerage_import_service,
                )
                result_payload = {
                    **import_result.__dict__,
                    "account_id": prepared.initial_account_id or import_result.account_id,
                }
        except Exception as exc:
            if prepared is not None:
                reason = log_brokerage_import_failure(
                    exc,
                    statement_id=prepared.statement_id,
                    request_id=prepared.request_id,
                    audit_logger=logger,
                )
                try:
                    async with maker() as err_db, err_db.begin():
                        await record_brokerage_import_failure(
                            err_db,
                            statement_id=prepared.statement_id,
                            user_id=user_id,
                            request_id=prepared.request_id,
                            reason=reason,
                        )
                except Exception as record_exc:  # noqa: BLE001
                    logger.warning(
                        "statement.brokerage_import.failure_not_recorded",
                        request_id=prepared.request_id,
                        statement_id=str(prepared.statement_id),
                        error_type=type(record_exc).__name__,
                    )
            raise
        logger.info(
            "statement.brokerage_import.completed",
            audit_event="statement.brokerage_import.completed",
            request_id=prepared.request_id,
            statement_id=str(prepared.statement_id),
            phase="brokerage_import_completed",
            broker=import_result.broker,
            parsed_positions=import_result.parsed_positions,
            created_atomic_positions=import_result.created_atomic_positions,
            existing_atomic_positions=import_result.existing_atomic_positions,
            reconcile_created=import_result.reconcile_created,
            reconcile_updated=import_result.reconcile_updated,
            reconcile_disposed=import_result.reconcile_disposed,
        )
        await refresh_market_data_for_brokerage_import(maker, user_id=user_id, payload=prepared.payload)
        return BrokerageImportResponse(**result_payload)

    assert request.payload is not None
    async with maker() as write_db, write_db.begin():
        result_payload = await import_payload_brokerage_positions(
            write_db,
            user_id=user_id,
            payload=request.payload,
            filename=request.filename,
            source_document_id=request.source_document_id,
            import_service=_brokerage_import_service,
        )
    await refresh_market_data_for_brokerage_import(maker, user_id=user_id, payload=request.payload)
    return BrokerageImportResponse(**result_payload)


@router.get("/holdings", response_model=HoldingsListResponse)
async def get_holdings(
    ctx: ReadCtx,
    as_of_date: date | None = Query(None, description="Calculate as of this date (default: today)"),
    include_disposed: bool = Query(False, description="Include disposed positions"),
    limit: int = Query(_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> HoldingsListResponse:
    """Get portfolio holdings with P&L."""
    db, user_id = ctx.db, ctx.user_id
    warnings: list[dict[str, str]] = []
    try:
        items, total = await portfolio_service.get_holdings_page(
            db=db,
            user_id=user_id,
            as_of_date=as_of_date,
            include_disposed=include_disposed,
            warnings=warnings,
            limit=limit,
            offset=offset,
            base_currency=await ctx.get_base_currency(),
        )
    except (PortfolioNotFoundError, AssetNotFoundError):
        return HoldingsListResponse(items=[], total=0, warnings=warnings)
    return HoldingsListResponse(items=items, total=total, warnings=warnings)


@router.get("/summary", response_model=PortfolioSummaryDashboardResponse)
async def get_portfolio_summary(
    ctx: ReadCtx,
    as_of_date: date | None = Query(None, description="Calculate as of this date (default: today)"),
) -> PortfolioSummaryDashboardResponse:
    """Get portfolio summary with YTD realized P&L and dividend income."""
    return await portfolio_service.get_portfolio_summary_dashboard(
        db=ctx.db, user_id=ctx.user_id, as_of_date=as_of_date, base_currency=await ctx.get_base_currency()
    )


@router.get("/{ticker}/dividends", response_model=list[DividendEventResponse])
async def get_holding_dividends(
    ticker: str,
    ctx: ReadCtx,
    limit: int = Query(_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> list[DividendEventResponse]:
    """List dividend events for a holding ticker."""
    dividends = await _investment_accounting_service.list_holding_dividends(
        ctx.db, user_id=ctx.user_id, ticker=ticker, limit=limit, offset=offset
    )
    return [_dividend_response(d) for d in dividends]


async def _prefetch_trade_or_dividend_fx(
    maker,
    *,
    user_id: UUID,
    currency: str,
    rate_date: date,
) -> tuple[str, Decimal | None]:
    """Resolve user base currency and prefetch FX rate outside any write transaction."""
    async with maker() as read_db:
        base_currency = await get_effective_base_currency(read_db, user_id=user_id)
        await read_db.rollback()
    normalized_ccy = normalize_currency_code(currency)
    fx_rate: Decimal | None = None
    if normalized_ccy != base_currency:
        async with maker() as fx_db:
            fx_rate = await get_exchange_rate(fx_db, normalized_ccy, base_currency, rate_date, lazy_load=True)
            if fx_db.in_transaction():
                await fx_db.commit()
    return base_currency, fx_rate


@router.post("/{ticker}/dividends", response_model=DividendEventResponse, status_code=status.HTTP_201_CREATED)
async def create_holding_dividend(
    ticker: str,
    request: DividendCreateRequest,
    user_id: CurrentUserId,
) -> DividendEventResponse:
    """Record dividend income for an existing current-user holding."""
    maker = get_session_maker()
    base_currency, fx_rate = await _prefetch_trade_or_dividend_fx(
        maker, user_id=user_id, currency=request.currency, rate_date=request.payment_date
    )
    async with maker() as db, db.begin():
        dividend = await _investment_accounting_service.record_holding_dividend(
            db,
            user_id=user_id,
            ticker=ticker,
            payment_date=request.payment_date,
            amount=request.amount,
            currency=request.currency,
            dividend_type=request.dividend_type,
            withholding_tax=request.withholding_tax,
            cash_account_id=request.cash_account_id,
            dividend_income_account_id=request.dividend_income_account_id,
            withholding_tax_account_id=request.withholding_tax_account_id,
            base_currency=base_currency,
            fx_rate=fx_rate,
        )

        entry_id = getattr(dividend, "journal_entry_id", None)
        await db.flush()
        await db.refresh(dividend)
        return _dividend_response(dividend, journal_entry_id=entry_id)


@router.post("/trades", response_model=TradeRecordResponse, status_code=status.HTTP_201_CREATED)
async def record_portfolio_trade(request: TradeCreateRequest, user_id: CurrentUserId) -> TradeRecordResponse:
    """Record a buy or sell trade with lot tracking and balanced ledger posting."""
    maker = get_session_maker()
    base_currency, fx_rate = await _prefetch_trade_or_dividend_fx(
        maker, user_id=user_id, currency=request.currency, rate_date=request.transaction_date
    )
    async with maker() as db, db.begin():
        result = await _investment_accounting_service.record_trade(
            db,
            user_id=user_id,
            side=request.side,
            transaction_date=request.transaction_date,
            asset_identifier=request.asset_identifier,
            quantity=request.quantity,
            unit_price=request.unit_price,
            currency=request.currency,
            fees=request.fees,
            cost_basis_method=request.cost_basis_method.value,
            cash_account_id=request.cash_account_id,
            investment_account_id=request.investment_account_id,
            realized_pnl_account_id=request.realized_pnl_account_id,
            base_currency=base_currency,
            fx_rate=fx_rate,
        )
        await db.flush()
        await db.refresh(result.transaction)
        await db.refresh(result.position)
        return TradeRecordResponse(
            transaction_id=result.transaction.id,
            position_id=result.position.id,
            journal_entry_id=result.journal_entry.id,
            side=request.side,
            asset_identifier=result.transaction.asset_identifier,
            quantity=result.transaction.quantity,
            unit_price=result.transaction.unit_price,
            gross_amount=to_money(result.transaction.gross_amount),
            fees=to_money(result.transaction.fees),
            cost_basis=to_money(result.transaction.cost_basis),
            realized_pnl=to_money(result.transaction.realized_pnl),
            currency=result.transaction.currency,
            position_quantity=result.position.quantity,
            position_cost_basis=(
                to_money(result.position.cost_basis) if result.position.cost_basis is not None else None
            ),
        )


@router.get("/{ticker}/realized", response_model=list[RealizedLotResponse])
async def get_holding_realized_lots(
    ticker: str,
    ctx: ReadCtx,
    limit: int = Query(_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> list[RealizedLotResponse]:
    """List lot-level realized P&L rows for a holding ticker."""
    rows = await _position_service.list_realized_lots(
        ctx.db, user_id=ctx.user_id, ticker=ticker, limit=limit, offset=offset
    )
    return [
        RealizedLotResponse(
            lot_id=txn.id,
            acquired_date=(acq := pos.acquisition_date if pos else None),
            sold_date=txn.transaction_date,
            quantity=txn.quantity or Decimal("0.000000"),
            basis=to_money(txn.cost_basis or Decimal("0.00")),
            proceeds=to_money(
                txn.cost_basis + txn.realized_pnl
                if txn.cost_basis is not None and txn.realized_pnl is not None
                else txn.gross_amount - txn.fees
            ),
            gain_loss=to_money(txn.realized_pnl or Decimal("0.00")),
            holding_period=(txn.transaction_date - acq).days if acq else None,
            currency=txn.currency,
        )
        for txn, pos in rows
    ]


@router.patch("/{ticker}", response_model=CostBasisMethodUpdateResponse)
async def update_holding_cost_basis_method(
    ticker: str,
    request: CostBasisMethodUpdateRequest,
    ctx: Ctx,
) -> CostBasisMethodUpdateResponse:
    """Persist cost-basis method for all active positions matching a holding ticker."""
    updated_count = await _position_service.update_cost_basis_method(
        ctx.db, user_id=ctx.user_id, ticker=ticker, cost_basis_method=request.cost_basis_method
    )
    if updated_count == 0:
        raise ResourceNotFoundError("Holding not found")
    await ctx.db.flush()
    return CostBasisMethodUpdateResponse(updated_count=updated_count, cost_basis_method=request.cost_basis_method)


@router.get("/performance/report-schedule", response_model=InvestmentPerformanceReportScheduleResponse)
async def get_investment_performance_report_schedule(
    ctx: ReadCtx,
    period_start: date | None = Query(None, description="Report period start date (default: Jan 1 of period end year)"),
    period_end: date | None = Query(None, description="Report period end date (default: today)"),
    as_of_date: date | None = Query(None, description="Valuation date (default: period_end)"),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
) -> InvestmentPerformanceReportScheduleResponse:
    """Build the report-ready investment performance schedule."""
    db, user_id = ctx.db, ctx.user_id
    period_end = period_end or date.today()
    period_start = period_start or date(period_end.year, 1, 1)
    as_of_date = as_of_date or period_end
    if period_start > period_end:
        raise PreconditionFailedError("period_start must be <= period_end")
    if as_of_date < period_end:
        raise PreconditionFailedError("as_of_date must be >= period_end")
    base_currency = await ctx.get_base_currency()
    resolved_currency = currency.strip().upper() if currency is not None else base_currency
    return await build_investment_performance_report_schedule(
        db,
        user_id,
        period_start=period_start,
        period_end=period_end,
        as_of_date=as_of_date,
        currency=resolved_currency,
        base_currency=base_currency,
    )


@router.get("/allocation/sector", response_model=list[AllocationBreakdownResponse])
async def get_sector_allocation(
    ctx: ReadCtx,
    as_of_date: date | None = Query(None, description="Calculate as of this date (default: today)"),
    limit: int = Query(_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> list[AllocationBreakdownResponse]:
    """Get sector allocation breakdown."""
    return await _allocation_response(
        sector_allocation_breakdowns, ctx=ctx, as_of_date=as_of_date, limit=limit, offset=offset
    )


@router.get("/allocation/geography", response_model=list[AllocationBreakdownResponse])
async def get_geography_allocation(
    ctx: ReadCtx,
    as_of_date: date | None = Query(None, description="Calculate as of this date (default: today)"),
    limit: int = Query(_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> list[AllocationBreakdownResponse]:
    """Get geography allocation breakdown."""
    return await _allocation_response(
        geography_allocation_breakdowns, ctx=ctx, as_of_date=as_of_date, limit=limit, offset=offset
    )


@router.get("/allocation/asset-class", response_model=list[AllocationBreakdownResponse])
async def get_asset_class_allocation(
    ctx: ReadCtx,
    as_of_date: date | None = Query(None, description="Calculate as of this date (default: today)"),
    limit: int = Query(_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT, description="Maximum items to return"),
    offset: int = Query(0, ge=0, description="Number of items to skip"),
) -> list[AllocationBreakdownResponse]:
    """Get asset class allocation breakdown."""
    return await _allocation_response(
        asset_class_allocation_breakdowns, ctx=ctx, as_of_date=as_of_date, limit=limit, offset=offset
    )
