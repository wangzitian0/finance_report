"""``pricing`` — the backend implementation of the ``pricing`` package (#1610).

The price/valuation **observation + resolution** SSOT (design review
2026-07-06): *an observation that a subject was worth X at time T, from a
source, with an authority rank — plus the resolution policy for conflicting
observations*. See ``common/pricing/readme.md`` for the full model and the
boundary rulings (FX split with audit, the extraction event-ingest boundary,
bitemporal semantics, append-only overrides).

This package ships the pure ``base/`` layer (subject identity, the
append-only ``PriceObservation`` aggregate, the repository port),
``resolve()`` (implementation-pure, physically in ``extension/`` per
``KIND_LAYER``), ``SqlObservationRepository`` (a read-only adapter over the
4 legacy tables — schema-preserving on purpose: the physical store keeps the
legacy shapes while every read already goes through the unified
subject+resolve path), the two user-scoped write recorders
(``record_manual_valuation``/``record_override`` — each also publishes
``PriceObserved`` through the platform outbox, atomically with the write),
the full FX lookup surface absorbed from the retired ``services/fx.py``
(#1610 P2 — ``get_exchange_rate`` + the ``convert_*`` pair +
``get_average_rate`` with ``fx_warnings``/average-window parity, plus
``PrefetchedFxRates``), the manual-valuation balance-sheet line builder
(``build_manual_valuation_lines``, absorbed from
``services/reporting/manual_valuation.py``), the crawler sync
(``sync_fx_rates``/``sync_stock_prices``/``ensure_market_data_fresh``/
``get_market_data_status``/``resolve_missing_fx_rate`` — pure "given these
scopes, sync/report on them"; discovering *which* scopes from the user's
ledger is the caller's job, see ``extension/market_data/service.py``), the
daily crawl orchestrator (``run_daily_market_data_sync`` — scopes injected by
the composition root's :data:`MarketDataScopeProvider`, absorbed from
``services/market_data_scheduler.py``), and the extraction-event ingest
subscriber (``ingest_statement_price`` + ``subscribe_price_ingest``, #1642 —
the first cross-domain event consumer; see ``extension/ingest.py``). The
``data/`` projections remain reserved (declared in the contract's ``units``
with no module path) for a later commit.
"""

from __future__ import annotations

from src.pricing.base import (
    Authority,
    ManualValuationRecorded,
    MarketDataOverrideFact,
    NoObservationError,
    ObservationRepository,
    ObservationSource,
    PriceableSubject,
    PriceObservation,
    PriceObserved,
    PriceSource,
    PricingError,
    ResolutionPolicy,
    StockPriceFact,
)
from src.pricing.base.contribution import MarketValuationSelection
from src.pricing.base.manual_valuation import (
    ManualValuationBasis,
    ManualValuationComponentType,
    ManualValuationFact,
    ManualValuationLiquidityClass,
)
from src.pricing.extension import (
    MARKET_DATA_QUANTITY_UNIT,
    ExchangeRateLookup,
    FetchedFreshnessSync,
    FetchedMarketSync,
    FetchedScopeSync,
    FxWarning,
    ManualValuationAttestationPolicy,
    MarketDataScopeProvider,
    MarketDataScopes,
    MarketDataScopeStatus,
    MarketDataSyncResult,
    PlannedFreshnessSync,
    PlannedMarketSync,
    PlannedScopeSync,
    PrefetchedFxRates,
    ResolvedMarketValuationPolicy,
    ResolvedValuationContribution,
    SqlObservationRepository,
    convert_amount,
    convert_money,
    ensure_market_data_fresh,
    fetch_planned_freshness,
    fetch_planned_fx_sync,
    fetch_planned_stock_sync,
    get_average_rate,
    get_exchange_rate,
    get_exchange_rate_series,
    get_latest_synced_stock_price,
    get_manual_override_price_on_date,
    get_market_data_status,
    ingest_statement_price,
    list_available_fx_currencies,
    list_current_manual_valuation_facts,
    list_latest_synced_stock_prices,
    list_manual_override_prices_on_date,
    list_market_data_overrides,
    persist_fetched_freshness,
    persist_fetched_fx_sync,
    persist_fetched_stock_sync,
    plan_fx_sync,
    plan_market_data_freshness,
    plan_stock_sync,
    pricing_trace_policy_registry,
    record_manual_valuation,
    record_override,
    refresh_market_data_for_scopes,
    resolve,
    resolve_manual_valuation_contributions,
    resolve_missing_fx_rate,
    resolve_selected_market_valuation_contribution,
    resolve_valuation_contribution,
    run_daily_market_data_sync,
    subscribe_price_ingest,
    sync_fx_rates,
    sync_stock_prices,
)
from src.pricing.extension.valuation import (
    ValuationComponentItem,
    ValuationComponentsResult,
    ValuationService,
    ValuationServiceError,
    build_manual_valuation_lines,
    build_manual_valuation_lines_series,
)

__all__ = [
    "Authority",
    "ExchangeRateLookup",
    "FetchedFreshnessSync",
    "FetchedMarketSync",
    "FetchedScopeSync",
    "FxWarning",
    "MARKET_DATA_QUANTITY_UNIT",
    "MarketDataOverrideFact",
    "MarketDataScopeProvider",
    "MarketDataScopeStatus",
    "MarketDataScopes",
    "MarketDataSyncResult",
    "ManualValuationBasis",
    "ManualValuationAttestationPolicy",
    "ManualValuationComponentType",
    "ManualValuationFact",
    "ManualValuationLiquidityClass",
    "ManualValuationRecorded",
    "MarketValuationSelection",
    "NoObservationError",
    "ObservationRepository",
    "ObservationSource",
    "PlannedFreshnessSync",
    "PlannedMarketSync",
    "PlannedScopeSync",
    "PrefetchedFxRates",
    "PriceObservation",
    "PriceObserved",
    "PriceSource",
    "PriceableSubject",
    "PricingError",
    "ResolutionPolicy",
    "ResolvedValuationContribution",
    "ResolvedMarketValuationPolicy",
    "SqlObservationRepository",
    "StockPriceFact",
    "ValuationComponentItem",
    "ValuationComponentsResult",
    "ValuationService",
    "ValuationServiceError",
    "build_manual_valuation_lines",
    "build_manual_valuation_lines_series",
    "convert_amount",
    "convert_money",
    "ensure_market_data_fresh",
    "fetch_planned_freshness",
    "fetch_planned_fx_sync",
    "fetch_planned_stock_sync",
    "get_average_rate",
    "get_exchange_rate",
    "get_exchange_rate_series",
    "get_latest_synced_stock_price",
    "get_manual_override_price_on_date",
    "get_market_data_status",
    "ingest_statement_price",
    "list_available_fx_currencies",
    "list_current_manual_valuation_facts",
    "list_latest_synced_stock_prices",
    "list_manual_override_prices_on_date",
    "list_market_data_overrides",
    "persist_fetched_freshness",
    "persist_fetched_fx_sync",
    "persist_fetched_stock_sync",
    "plan_fx_sync",
    "plan_market_data_freshness",
    "plan_stock_sync",
    "record_manual_valuation",
    "record_override",
    "refresh_market_data_for_scopes",
    "resolve",
    "resolve_manual_valuation_contributions",
    "resolve_selected_market_valuation_contribution",
    "resolve_valuation_contribution",
    "resolve_missing_fx_rate",
    "run_daily_market_data_sync",
    "pricing_trace_policy_registry",
    "register_orm",
    "subscribe_price_ingest",
    "sync_fx_rates",
    "sync_stock_prices",
]


def __getattr__(name: str) -> object:
    # Temporary compatibility alias for PR #3216 locked test helper
    # (`apps/backend/tests/extraction/_statement_run_helpers.py:132`).
    if name == "FxRate":
        from src.pricing.orm.market_data import FxRate

        return FxRate
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def register_orm() -> None:
    """Register pricing ORM mappers on Base.metadata."""
    from src.pricing.orm import (  # noqa: F401
        manual_valuation as _manual_valuation,
        market_data as _market_data,
        market_data_override as _market_data_override,
        statement_observation as _statement_observation,
    )
