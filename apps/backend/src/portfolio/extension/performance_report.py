"""Investment performance report-schedule assembly."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import cast, overload
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import Currency, to_money
from src.audit.ratio import Ratio
from src.extraction import AtomicPositionFact, list_atomic_positions_for_user
from src.portfolio.orm.portfolio import PositionStatus
from src.portfolio.base.errors import (
    AssetNotFoundError,
    InsufficientDataError,
    PerformanceError,
    PortfolioNotFoundError,
)
from src.portfolio.extension import allocation, performance
from src.portfolio.extension.holdings import list_of_each_position, portfolio_service, price_newer_than_list
from src.pricing import (
    MarketDataOverrideFact,
    StockPriceFact,
    list_latest_synced_stock_prices,
    list_market_data_overrides,
)

from src.portfolio.base.performance_types import (
    HoldingResponse,
    InvestmentPerformanceAllocationRow,
    InvestmentPerformanceDataFreshness,
    InvestmentPerformanceHoldingRow,
    InvestmentPerformanceMarketValuationSelection,
    InvestmentPerformanceReportScheduleResponse,
)


@overload
def _percent(value: Decimal) -> Decimal: ...


@overload
def _percent(value: None) -> None: ...


def _percent(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    ratio = Ratio.from_percent(value)
    return ratio.to_percent()


def _stock_symbol(asset_identifier: str) -> str:
    return asset_identifier.strip().upper()


def _market_valuation_selections(
    *,
    holdings: list[HoldingResponse],
    stock_prices_by_symbol: dict[str, StockPriceFact],
    lists: dict[UUID, AtomicPositionFact],
    as_of_date: date,
    used_report_preparation_evidence: bool,
) -> list[InvestmentPerformanceMarketValuationSelection]:
    """Publish only external prices that the point-in-time schedule actually rendered."""
    if used_report_preparation_evidence:
        return []

    selections: dict[tuple[str, UUID], InvestmentPerformanceMarketValuationSelection] = {}
    for holding in holdings:
        if holding.quantity == Decimal("0"):
            continue
        stock_price = price_newer_than_list(
            stock_prices_by_symbol.get(_stock_symbol(holding.asset_identifier)),
            lists.get(holding.id),
        )
        if stock_price is None:
            continue
        observation_id = cast(UUID, stock_price.id)
        selections[(holding.asset_identifier, observation_id)] = InvestmentPerformanceMarketValuationSelection(
            asset_identifier=holding.asset_identifier,
            observation_id=observation_id,
            requested_as_of=as_of_date,
        )
    return [selections[key] for key in sorted(selections)]


def _source_document_links(source_documents: object) -> list[str]:
    if isinstance(source_documents, list):
        docs = source_documents
    elif isinstance(source_documents, dict):
        docs = source_documents.get("documents") or source_documents.get("source_documents") or [source_documents]
    else:
        docs = []

    return [
        f"{doc.get('doc_type') or doc.get('type') or 'source'}:{doc_id}"
        for doc in docs
        if isinstance(doc, dict) and (doc_id := doc.get("doc_id") or doc.get("id") or doc.get("source_id"))
    ]


def _freshness_link(asset_identifier: str, source_kind: str, source_id: object, evidence_date: date) -> str:
    return f"price_source:{source_kind}:{asset_identifier}:{source_id}:{evidence_date.isoformat()}"


async def _report_preparation_holdings(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date,
    *,
    base_currency: str | None = None,
) -> list[HoldingResponse]:
    """Load current holdings only when post-period manual prices evidence report preparation."""
    override_rows = await list_market_data_overrides(
        db,
        user_id=user_id,
        as_of_date=as_of_date,
        future_manual_only=True,
    )
    override_assets = {override.asset_identifier for override in override_rows}
    if not override_assets:
        return []

    try:
        current_holdings = await portfolio_service.get_holdings(
            db=db, user_id=user_id, include_disposed=True, base_currency=base_currency
        )
    except (PortfolioNotFoundError, AssetNotFoundError):
        return []

    return [h for h in current_holdings if h.asset_identifier in override_assets and h.status == PositionStatus.ACTIVE]


async def build_investment_performance_report_schedule(
    db: AsyncSession,
    user_id: UUID,
    *,
    period_start: date,
    period_end: date,
    as_of_date: date,
    currency: str,
    base_currency: str | None = None,
) -> InvestmentPerformanceReportScheduleResponse:
    """Assemble the report-ready investment performance schedule."""
    notes: list[str] = [
        "Cost basis uses the holding-level cost-basis method where available.",
        (
            "Market values use the latest available brokerage or market-data snapshot on or before the as-of date; "
            "report-preparation overrides after the as-of date are disclosed when they evidence active holdings."
        ),
    ]

    _ = base_currency
    schedule_currency = Currency.of(currency).code
    used_report_preparation_evidence = False
    try:
        holdings = list(
            await portfolio_service.get_holdings(
                db=db, user_id=user_id, as_of_date=as_of_date, include_disposed=True, base_currency=schedule_currency
            )
        )
    except (PortfolioNotFoundError, AssetNotFoundError):
        holdings = []

    if not holdings:
        holdings = await _report_preparation_holdings(
            db=db, user_id=user_id, as_of_date=as_of_date, base_currency=schedule_currency
        )
        used_report_preparation_evidence = bool(holdings)
        notes.append(
            "No holdings snapshot existed on or before the as-of date; the schedule used active holdings "
            "with post-period manual market-data overrides as report-preparation evidence."
            if used_report_preparation_evidence
            else "No portfolio holdings were available for the requested as-of date."
        )

    asset_identifiers = [holding.asset_identifier for holding in holdings]

    async def _metric_or_note(metric_name: str, calculation):
        try:
            return await calculation()
        except (InsufficientDataError, PerformanceError) as exc:
            notes.append(f"{metric_name} unavailable: {exc}")
            return None

    xirr_error: Exception | None = None
    try:
        xirr = await performance.calculate_xirr(
            db=db, user_id=user_id, as_of_date=as_of_date, base_currency=schedule_currency
        )
        mwr = xirr
    except (InsufficientDataError, PerformanceError) as exc:
        xirr = None
        mwr = None
        xirr_error = exc
        notes.append(f"XIRR unavailable: {exc}")

    twr = await _metric_or_note(
        "TWR",
        lambda: performance.calculate_time_weighted_return(
            db=db, user_id=user_id, period_start=period_start, period_end=period_end, base_currency=schedule_currency
        ),
    )
    if xirr_error is not None:
        notes.append(f"MWR unavailable: {xirr_error}")
    dividend_yield = await _metric_or_note(
        "Dividend yield",
        lambda: performance.calculate_dividend_yield(
            db=db, user_id=user_id, as_of_date=as_of_date, base_currency=schedule_currency
        ),
    )

    realized_by_asset, realized_source_refs = await portfolio_service.get_realized_pnl_by_asset(
        db, user_id, start_date=period_start, end_date=period_end, target_currency=schedule_currency
    )
    source_links: set[str] = {"report_section:investment_performance", *realized_source_refs}
    dividend_by_asset = await portfolio_service.get_dividend_income_by_asset(
        db, user_id, start_date=period_start, end_date=period_end, target_currency=schedule_currency
    )

    holding_rows: list[InvestmentPerformanceHoldingRow] = []
    for holding in holdings:
        # The holdings loader already converts value and cost to the schedule currency.
        market_value = to_money(holding.market_value)
        if holding.cost_basis is None and holding.status == PositionStatus.ACTIVE:
            notes.append(
                f"No purchase is recorded for {holding.asset_identifier}; "
                "cost basis and unrealized profit are not available."
            )
        holding_rows.append(
            InvestmentPerformanceHoldingRow(
                asset_identifier=holding.asset_identifier,
                quantity=holding.quantity,
                cost_basis=holding.cost_basis,
                market_value=market_value,
                unrealized_pnl=holding.unrealized_pnl,
                realized_pnl=to_money(realized_by_asset.get(holding.asset_identifier, Decimal("0.00"))),
                dividend_income=to_money(dividend_by_asset.get(holding.asset_identifier, Decimal("0.00"))),
                currency=schedule_currency,
            )
        )

    allocation_rows: list[InvestmentPerformanceAllocationRow] = [
        InvestmentPerformanceAllocationRow(
            dimension=dimension,
            category=row.category,
            value=to_money(row.value),
            percentage=_percent(row.percentage),
            count=row.count,
        )
        for dimension, loader in (
            ("sector", allocation.get_sector_allocation),
            ("geography", allocation.get_geography_allocation),
            ("asset_class", allocation.get_asset_class_allocation),
        )
        for row in await loader(db=db, user_id=user_id, as_of_date=as_of_date, base_currency=schedule_currency)
    ]
    if used_report_preparation_evidence and not allocation_rows and holding_rows:
        total_market_value = sum((row.market_value for row in holding_rows), Decimal("0.00"))
        for dimension, attribute in (("sector", "sector"), ("geography", "geography"), ("asset_class", "asset_type")):
            grouped: dict[str, tuple[Decimal, int]] = {}
            for holding, holding_row in zip(holdings, holding_rows, strict=True):
                category = getattr(holding, attribute) or "Unclassified"
                cur_val, cur_cnt = grouped.get(category, (Decimal("0.00"), 0))
                grouped[category] = (cur_val + holding_row.market_value, cur_cnt + 1)
            for category, (value, count) in grouped.items():
                allocation_rows.append(
                    InvestmentPerformanceAllocationRow(
                        dimension=dimension,
                        category=category,
                        value=to_money(value),
                        percentage=Ratio.fraction_or_zero(value, total_market_value).to_percent(),
                        count=count,
                    )
                )
        notes.append("Allocation rows use report-preparation holdings when as-of allocation snapshots are unavailable.")

    atomics = await list_atomic_positions_for_user(
        db,
        user_id,
        asset_identifiers=asset_identifiers if used_report_preparation_evidence and asset_identifiers else None,
        as_of_date=None if (used_report_preparation_evidence and asset_identifiers) else as_of_date,
    )
    for atomic in atomics:
        source_links.update(_source_document_links(atomic.source_documents))
    lists = await list_of_each_position(
        db, user_id, set(asset_identifiers), None if used_report_preparation_evidence else as_of_date
    )

    overrides = await list_market_data_overrides(db, user_id=user_id, as_of_date=as_of_date)
    if asset_identifiers:
        prep_overrides = await list_market_data_overrides(
            db,
            user_id=user_id,
            as_of_date=as_of_date,
            asset_identifiers=asset_identifiers,
            future_manual_only=True,
        )
        overrides.extend(prep_overrides)
        overrides.sort(key=lambda ov: ov.price_date, reverse=True)
    latest_override = overrides[0] if overrides else None
    latest_override_by_asset: dict[str, MarketDataOverrideFact] = {}
    for ov in overrides:
        latest_override_by_asset.setdefault(ov.asset_identifier, ov)

    stock_symbols = {_stock_symbol(aid) for aid in asset_identifiers}
    latest_stock_price_by_symbol = await list_latest_synced_stock_prices(
        db,
        symbols=stock_symbols,
        as_of_date=as_of_date,
    )

    price_dates: list[date] = []
    providers: set[str] = set()
    stale_holdings: list[str] = []
    for holding in holdings:
        asset_identifier = holding.asset_identifier
        candidates: list[tuple[date, str, object, str | None]] = []
        if (matched_ov := latest_override_by_asset.get(asset_identifier)) is not None:
            candidates.append((matched_ov.price_date, "market_data_override", matched_ov.id, matched_ov.source.value))
        # A list that holds nothing is no evidence of the price of what is still held.
        if (matched_at := lists.get(holding.id)) is not None and (matched_at.quantity or not holding.quantity):
            candidates.append((matched_at.snapshot_date, "atomic_position", matched_at.id, matched_at.broker))
        if (matched_sp := latest_stock_price_by_symbol.get(_stock_symbol(asset_identifier))) is not None:
            candidates.append((matched_sp.price_date, "stock_price", matched_sp.id, matched_sp.source))

        if not candidates:
            stale_holdings.append(asset_identifier)
            continue

        evidence_date, source_kind, source_id, provider = max(candidates, key=lambda c: c[0])
        price_dates.append(evidence_date)
        source_links.add(_freshness_link(asset_identifier, source_kind, source_id, evidence_date))
        if provider:
            providers.add(provider)
        if evidence_date < as_of_date:
            stale_holdings.append(asset_identifier)

    data_freshness = InvestmentPerformanceDataFreshness(
        latest_price_date=max(price_dates) if price_dates else None,
        market_data_provider=", ".join(sorted(providers)) if providers else None,
        stale=bool(stale_holdings),
        stale_holdings=sorted(stale_holdings),
        manual_override_basis=(
            f"{latest_override.asset_identifier}:{latest_override.price_date.isoformat()}"
            if latest_override is not None
            else None
        ),
    )
    if data_freshness.stale:
        notes.append("One or more market values use stale data relative to the requested as-of date.")

    return InvestmentPerformanceReportScheduleResponse(
        period_start=period_start,
        period_end=period_end,
        as_of_date=as_of_date,
        currency=schedule_currency,
        xirr=_percent(xirr),
        time_weighted_return=_percent(twr),
        money_weighted_return=_percent(mwr),
        realized_pnl=to_money(sum(realized_by_asset.values(), Decimal("0.00"))),
        unrealized_pnl=(
            to_money(sum((row.unrealized_pnl or Decimal("0.00") for row in holding_rows), Decimal("0.00")))
            # A disposed row holds nothing: only the held rows decide if the total is known.
            if all(
                row.unrealized_pnl is not None
                for row, holding in zip(holding_rows, holdings, strict=True)
                if holding.status == PositionStatus.ACTIVE
            )
            else None
        ),
        dividend_income=to_money(sum(dividend_by_asset.values(), Decimal("0.00"))),
        dividend_yield=_percent(dividend_yield),
        holdings=holding_rows,
        market_valuation_selections=_market_valuation_selections(
            holdings=holdings,
            stock_prices_by_symbol=latest_stock_price_by_symbol,
            lists=lists,
            as_of_date=as_of_date,
            used_report_preparation_evidence=used_report_preparation_evidence,
        ),
        allocation=allocation_rows,
        data_freshness=data_freshness,
        source_links=sorted(source_links),
        notes=notes,
    )
