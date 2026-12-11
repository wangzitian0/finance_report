"""Portfolio management service - Holdings and P&L calculations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import (
    DataProvenance,
    ExchangeRate,
    MoneyError,
    convert as _money_convert,
    normalize_currency_code,
)
from src.audit.money import Currency, Money, to_money
from src.audit.quantity import Quantity, Unit
from src.audit.ratio import Ratio
from src.audit.unit_price import UnitPrice
from src.extraction import (
    AtomicPositionFact,
    atomic_position_max_snapshot_date_scalar,
    batch_latest_atomic_positions_by_asset,
    get_latest_atomic_position_for_asset,
    list_atomic_position_asset_brokers_for_user,
    list_latest_atomic_positions_by_asset_broker,
)
from src.ledger import (
    Direction,
    account_name_scalar_subquery,
    list_account_names_by_ids,
    list_dividend_income_lines,
)
from src.observability import get_logger
from src.platform import paginate, require_base_currency
from src.portfolio.base.errors import (
    AssetNotFoundError,
    PortfolioNotFoundError,
)
from src.portfolio.base.position_lot_reconciler import (
    PortfolioVerificationState,
    reconcile_position_and_lots,
)
from src.portfolio.orm.portfolio import (
    DividendIncome,
    InvestmentTransaction,
    InvestmentTransactionType,
    ManagedPosition,
    PositionStatus,
)
from src.pricing import (
    NoObservationError,
    PrefetchedFxRates,
    PricingError,
    StockPriceFact,
    convert_amount,
    get_latest_synced_stock_price,
    get_manual_override_price_on_date,
    list_latest_synced_stock_prices,
    list_manual_override_prices_on_date,
)

from src.portfolio.base.performance_types import (
    HoldingResponse,
    PortfolioSummaryDashboardResponse,
    PortfolioSummaryResponse,
)

logger = get_logger(__name__)

PORTFOLIO_QUANTITY_UNIT = Unit("units")


async def _account_names_by_id(
    db: AsyncSession,
    user_id: UUID,
    account_ids: set[UUID],
) -> dict[UUID, str]:
    """Resolve account display names for a set of ManagedPosition.account_ids (#1675 D4)."""
    return await list_account_names_by_ids(db, user_id=user_id, account_ids=account_ids)


def _derive_provenance(source_documents: object) -> DataProvenance | None:
    """Return 'imported' only when concrete doc_id evidence exists (#868/#888)."""
    docs = source_documents.get("documents", []) if isinstance(source_documents, dict) else source_documents
    if isinstance(docs, list) and any(isinstance(doc, dict) and doc.get("doc_id") for doc in docs):
        return "imported"
    return None


def _atomic_snapshot_unit_price(snapshot: AtomicPositionFact) -> Decimal:
    """Derive unit price from an AtomicPosition market value and quantity."""
    snapshot_quantity = Quantity(snapshot.quantity, PORTFOLIO_QUANTITY_UNIT).quantize()
    return snapshot.market_value / snapshot_quantity.value if not snapshot_quantity.is_zero() else snapshot.market_value


def _atomic_snapshot_cost_money(snapshot: AtomicPositionFact | None, target_quantity: Quantity) -> Money | None:
    """Derive cost basis in snapshot currency when an imported AtomicPosition states cost_basis or unit_cost."""
    if snapshot is None or target_quantity.is_zero():
        return None
    ccy = Currency.of(normalize_currency_code(snapshot.currency))
    if snapshot.cost_basis is not None:
        snap_qty = Quantity(snapshot.quantity, PORTFOLIO_QUANTITY_UNIT).quantize()
        if not snap_qty.is_zero() and snap_qty.value != target_quantity.value:
            return Money(to_money((snapshot.cost_basis * target_quantity.value) / snap_qty.value), ccy)
        return Money(to_money(snapshot.cost_basis), ccy)
    if snapshot.unit_cost is not None:
        return Money(to_money(snapshot.unit_cost * target_quantity.value), ccy)
    return None


def _convert_amount_with_prefetched(
    amount: Decimal,
    currency: str,
    target_currency: str,
    rate_date: date,
    fx_rates: PrefetchedFxRates,
) -> Decimal:
    """Convert amount into target_currency using prefetched FX rates."""
    source_code = normalize_currency_code(currency)
    target_code = normalize_currency_code(target_currency)
    if source_code == target_code:
        return amount
    rate = fx_rates.get_rate(source_code, target_code, rate_date)
    if rate is None:
        raise NoObservationError(f"No FX rate available for {source_code}/{target_code} on {rate_date}")
    try:
        source, target = Currency.of(source_code), Currency.of(target_code)
        return _money_convert(Money(amount, source), ExchangeRate(source, target, rate)).amount
    except MoneyError as exc:
        raise PricingError(f"invalid FX conversion boundary for {source_code}/{target_code}: {exc}") from exc


def _convert_money_with_prefetched(
    money: Money,
    target_currency: str,
    rate_date: date,
    fx_rates: PrefetchedFxRates,
) -> Money:
    """Convert Money into target_currency using prefetched FX rates."""
    converted = _convert_amount_with_prefetched(
        money.amount,
        money.currency.code,
        target_currency,
        rate_date,
        fx_rates,
    )
    return Money(converted, Currency.of(target_currency))


def _convert_pnl_with_prefetched(
    *,
    value: Money,
    value_rate_date: date,
    cost: Money | None,
    cost_rate_date: date,
    target_currency: str,
    fx_rates: PrefetchedFxRates,
) -> tuple[Money, Money | None, Money | None, Ratio | None]:
    """Convert a holding's value and cost to target_currency and derive P&L + ratio.

    A position without a recorded purchase has no cost (#2920): cost, P&L and ratio are None.
    """
    converted_value = _convert_money_with_prefetched(value, target_currency, value_rate_date, fx_rates).quantize()
    if cost is None:
        return converted_value, None, None, None
    converted_cost = _convert_money_with_prefetched(cost, target_currency, cost_rate_date, fx_rates).quantize()
    pnl = converted_value - converted_cost
    return converted_value, converted_cost, pnl, Ratio.fraction_or_zero(pnl.amount, converted_cost.amount)


async def _batch_manual_overrides(
    db: AsyncSession,
    user_id: UUID,
    asset_identifiers: set[str],
    eval_date: date,
) -> dict[str, Decimal]:
    """Load manual price overrides on eval_date for a batch of asset identifiers."""
    return await list_manual_override_prices_on_date(
        db,
        user_id=user_id,
        asset_identifiers=asset_identifiers,
        price_date=eval_date,
    )


async def _batch_latest_synced_stock_prices(
    db: AsyncSession,
    asset_identifiers: set[str],
    eval_date: date,
) -> dict[str, StockPriceFact]:
    """Load latest synced StockPrice on or before eval_date per normalized symbol."""
    return await list_latest_synced_stock_prices(
        db,
        symbols=asset_identifiers,
        as_of_date=eval_date,
    )


async def _batch_latest_atomic_positions(
    db: AsyncSession,
    user_id: UUID,
    asset_identifiers: set[str],
    *,
    max_snapshot_date: date | None = None,
) -> dict[str, AtomicPositionFact]:
    """Load latest AtomicPosition per asset_identifier for a user."""
    return await batch_latest_atomic_positions_by_asset(
        db,
        user_id,
        asset_identifiers,
        max_snapshot_date=max_snapshot_date,
    )


async def _batch_latest_trade_prices(
    db: AsyncSession,
    user_id: UUID,
    position_ids: set[UUID],
    eval_date: date,
) -> dict[UUID, tuple[Decimal, str]]:
    """Load latest BUY/SELL unit price on or before eval_date per position as fallback for trade-only holdings (#2962)."""
    if not position_ids:
        return {}
    ranked = (
        select(
            InvestmentTransaction.id,
            func.row_number()
            .over(
                partition_by=InvestmentTransaction.position_id,
                order_by=[
                    InvestmentTransaction.transaction_date.desc(),
                    InvestmentTransaction.created_at.desc(),
                    InvestmentTransaction.id.desc(),
                ],
            )
            .label("rn"),
        )
        .where(
            InvestmentTransaction.user_id == user_id,
            InvestmentTransaction.position_id.in_(position_ids),
            InvestmentTransaction.transaction_date <= eval_date,
            InvestmentTransaction.unit_price.is_not(None),
            InvestmentTransaction.unit_price > 0,
        )
        .subquery()
    )
    rows = (
        await db.scalars(
            select(InvestmentTransaction).join(ranked, InvestmentTransaction.id == ranked.c.id).where(ranked.c.rn == 1)
        )
    ).all()
    return {
        txn.position_id: (Decimal(txn.unit_price), str(txn.currency))
        for txn in rows
        if txn.position_id is not None and txn.unit_price is not None
    }


@dataclass(frozen=True, slots=True)
class _RecordedPositionCost:
    """Aggregated recorded BUY/SELL cost and open quantity for a managed position."""

    net_cost: Decimal
    net_quantity: Decimal
    currency: str | None
    distinct_currencies: int


@dataclass(frozen=True, slots=True)
class _TradeActivitySummary:
    """Aggregated BUY/SELL counts, net quantity/cost, and max trade date up to ``as_of_date``."""

    buy_count: int
    sell_count: int
    net_cost: Decimal
    net_quantity: Decimal
    max_trade_date: date | None
    currency: str | None
    distinct_currencies: int

    def as_recorded_cost(self) -> _RecordedPositionCost | None:
        if self.buy_count <= 0:
            return None
        return _RecordedPositionCost(
            net_cost=self.net_cost,
            net_quantity=self.net_quantity,
            currency=self.currency,
            distinct_currencies=self.distinct_currencies,
        )


@dataclass(frozen=True, slots=True)
class PointInTimePositionFact:
    """Resolved 3-tier point-in-time position view (trades -> snapshots -> legacy position)."""

    position: ManagedPosition
    account_name: str | None
    quantity: Quantity
    cost_money: Money | None
    cost_rate_date: date
    status: PositionStatus
    disposal_date: date | None
    snapshot: AtomicPositionFact | None
    recorded_summary: _RecordedPositionCost | None
    lot_quantity: Decimal


@dataclass(frozen=True, slots=True)
class ValuedPointInTimePosition:
    """Point-in-time position valued in ``base_currency``."""

    fact: PointInTimePositionFact
    native_market_value: Money
    base_market_value: Decimal


async def _batch_trade_activity_summary(
    db: AsyncSession,
    user_id: UUID,
    position_ids: set[UUID],
    *,
    as_of_date: date | None = None,
) -> dict[UUID, _TradeActivitySummary]:
    """Return BUY/SELL counts, signed cost/quantity, and latest trade date per position."""
    if not position_ids:
        return {}
    signed_cost = case(
        (InvestmentTransaction.transaction_type == InvestmentTransactionType.BUY, InvestmentTransaction.cost_basis),
        else_=-InvestmentTransaction.cost_basis,
    )
    signed_qty = case(
        (InvestmentTransaction.transaction_type == InvestmentTransactionType.BUY, InvestmentTransaction.quantity),
        else_=-InvestmentTransaction.quantity,
    )
    filters = [
        InvestmentTransaction.user_id == user_id,
        InvestmentTransaction.position_id.in_(position_ids),
        InvestmentTransaction.transaction_type.in_((InvestmentTransactionType.BUY, InvestmentTransactionType.SELL)),
    ]
    if as_of_date is not None:
        filters.append(InvestmentTransaction.transaction_date <= as_of_date)

    rows = (
        await db.execute(
            select(
                InvestmentTransaction.position_id,
                func.count().filter(InvestmentTransaction.transaction_type == InvestmentTransactionType.BUY),
                func.count().filter(InvestmentTransaction.transaction_type == InvestmentTransactionType.SELL),
                func.sum(signed_cost),
                func.sum(signed_qty),
                func.max(InvestmentTransaction.transaction_date),
                func.min(InvestmentTransaction.currency),
                func.count(func.distinct(InvestmentTransaction.currency)),
            )
            .where(*filters)
            .group_by(InvestmentTransaction.position_id)
        )
    ).all()
    return {
        position_id: _TradeActivitySummary(
            buy_count=int(buy_count or 0),
            sell_count=int(sell_count or 0),
            net_cost=to_money(total_cost),
            net_quantity=Quantity(total_qty or Decimal("0"), PORTFOLIO_QUANTITY_UNIT).quantize().value,
            max_trade_date=max_trade_date,
            currency=tx_currency,
            distinct_currencies=int(distinct_ccy or 0),
        )
        for position_id, buy_count, sell_count, total_cost, total_qty, max_trade_date, tx_currency, distinct_ccy in rows
        if position_id is not None
    }


def _position_has_any_atomic_snapshot(
    position: ManagedPosition,
    account_names: dict[UUID, str],
    managed_by_asset: dict[str, list[ManagedPosition]],
    any_atomic_pairs: set[tuple[str, str | None]],
    any_atomic_assets: set[str],
) -> bool:
    if position.asset_identifier not in any_atomic_assets:
        return False
    meta_broker = str((position.position_metadata or {}).get("broker") or "").strip().lower()
    acct_broker = (account_names.get(position.account_id) or "").strip().lower()
    asset_pairs = {
        (asset, (broker or "").strip().lower())
        for asset, broker in any_atomic_pairs
        if asset == position.asset_identifier
    }
    return (
        (position.asset_identifier, meta_broker) in asset_pairs
        or (position.asset_identifier, acct_broker) in asset_pairs
        or len(managed_by_asset.get(position.asset_identifier, ())) == 1
    )


async def resolve_point_in_time_positions(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    include_disposed: bool = False,
    warnings: list[dict[str, str]] | None = None,
    managed_positions: Sequence[ManagedPosition] | None = None,
    account_names: dict[UUID, str] | None = None,
) -> list[PointInTimePositionFact]:
    """Reconstruct point-in-time holdings with 3-tier precedence in O(1) batched SQL queries (#2962)."""
    all_positions = (
        list(managed_positions)
        if managed_positions is not None
        else list(
            (
                await db.scalars(
                    select(ManagedPosition)
                    .where(ManagedPosition.user_id == user_id)
                    .order_by(ManagedPosition.asset_identifier, ManagedPosition.id)
                )
            ).all()
        )
    )
    if not all_positions and warnings is None:
        return []
    snapshots_le = await list_latest_atomic_positions_by_asset_broker(
        db,
        user_id,
        as_of_date=as_of_date,
        order_by_asset=True,
    )
    if not all_positions and not snapshots_le:
        return []

    if account_names is None:
        account_names = await _account_names_by_id(db, user_id, {p.account_id for p in all_positions})

    managed_by_asset: dict[str, list[ManagedPosition]] = {}
    for position in all_positions:
        managed_by_asset.setdefault(position.asset_identifier, []).append(position)

    snap_by_pos_id: dict[UUID, AtomicPositionFact] = {}
    for snapshot in snapshots_le:
        matched = _resolve_managed_position_for_snapshot(
            snapshot,
            managed_by_asset.get(snapshot.asset_identifier, ()),
            account_names,
        )
        if matched is None:
            logger.warning(
                "Skipping atomic snapshot without reconciled managed position",
                snapshot_id=str(snapshot.id),
                asset_identifier=snapshot.asset_identifier,
                as_of_date=as_of_date.isoformat(),
            )
            if warnings is not None:
                warnings.append(
                    {
                        "type": "unreconciled_snapshot_skipped",
                        "asset_identifier": snapshot.asset_identifier,
                        "as_of_date": as_of_date.isoformat(),
                        "message": (
                            f"Snapshot for {snapshot.asset_identifier} has no reconciled "
                            f"managed position and is excluded from holdings as of "
                            f"{as_of_date.isoformat()}."
                        ),
                    }
                )
            continue
        existing = snap_by_pos_id.get(matched.id)
        if existing is None or snapshot.snapshot_date >= existing.snapshot_date:
            snap_by_pos_id[matched.id] = snapshot

    if not all_positions:
        return []

    summaries = await _batch_trade_activity_summary(
        db,
        user_id,
        {p.id for p in all_positions},
        as_of_date=as_of_date,
    )

    needs_any_snapshot_check = any(
        p.id not in snap_by_pos_id and ((s := summaries.get(p.id)) is None or (s.buy_count == 0 and s.sell_count == 0))
        for p in all_positions
    )
    any_atomic_pairs: set[tuple[str, str | None]] = (
        await list_atomic_position_asset_brokers_for_user(db, user_id) if needs_any_snapshot_check else set()
    )
    any_atomic_assets = {asset for asset, _broker in any_atomic_pairs}

    post_snap_pos_ids = {
        pid
        for pid, snap in snap_by_pos_id.items()
        if (s := summaries.get(pid)) is not None
        and s.max_trade_date is not None
        and s.max_trade_date > snap.snapshot_date
    }
    pre_post_stats: dict[UUID, tuple[int, Decimal, Decimal]] = {}
    if post_snap_pos_ids:
        raw_trades = (
            await db.scalars(
                select(InvestmentTransaction).where(
                    InvestmentTransaction.user_id == user_id,
                    InvestmentTransaction.position_id.in_(post_snap_pos_ids),
                    InvestmentTransaction.transaction_date <= as_of_date,
                    InvestmentTransaction.transaction_type.in_(
                        (InvestmentTransactionType.BUY, InvestmentTransactionType.SELL)
                    ),
                )
            )
        ).all()
        accum_buy_count: dict[UUID, int] = dict.fromkeys(post_snap_pos_ids, 0)
        accum_pre_qty: dict[UUID, Decimal] = dict.fromkeys(post_snap_pos_ids, Decimal("0"))
        accum_post_delta: dict[UUID, Decimal] = dict.fromkeys(post_snap_pos_ids, Decimal("0"))
        for txn in raw_trades:
            if txn.position_id is None or txn.position_id not in snap_by_pos_id:
                continue
            snap_date = snap_by_pos_id[txn.position_id].snapshot_date
            delta = Decimal(txn.quantity or 0)
            signed = delta if txn.transaction_type == InvestmentTransactionType.BUY else -delta
            if txn.transaction_date <= snap_date:
                if txn.transaction_type == InvestmentTransactionType.BUY:
                    accum_buy_count[txn.position_id] += 1
                accum_pre_qty[txn.position_id] += signed
            else:
                accum_post_delta[txn.position_id] += signed
        pre_post_stats = {
            pid: (
                accum_buy_count[pid],
                Quantity(accum_pre_qty[pid], PORTFOLIO_QUANTITY_UNIT).quantize().value,
                accum_post_delta[pid],
            )
            for pid in post_snap_pos_ids
        }

    resolved: list[PointInTimePositionFact] = []
    for position in all_positions:
        summary = summaries.get(position.id)
        recorded_cost = summary.as_recorded_cost() if summary is not None else None
        snapshot = snap_by_pos_id.get(position.id)
        lot_quantity = recorded_cost.net_quantity if recorded_cost is not None else Decimal("0")

        if snapshot is not None:
            snap_qty = Quantity(snapshot.quantity, PORTFOLIO_QUANTITY_UNIT).quantize()
            if summary is None or summary.max_trade_date is None or snapshot.snapshot_date >= summary.max_trade_date:
                qty = snap_qty
                cost_target_qty = min(snap_qty.value, position.quantity_qty.quantize().value)
                if (
                    summary is not None
                    and summary.buy_count > 0
                    and summary.distinct_currencies == 1
                    and summary.currency
                    and (snap_qty.is_zero() or summary.net_quantity >= cost_target_qty)
                ):
                    cost_money: Money | None = Money(summary.net_cost, Currency.of(summary.currency))
                    cost_rate_date = position.acquisition_date
                else:
                    cost_money = _atomic_snapshot_cost_money(snapshot, snap_qty)
                    cost_rate_date = snapshot.snapshot_date if cost_money is not None else position.acquisition_date
                disposal_dt = snapshot.snapshot_date
            else:
                pre_buy_count, pre_net_qty, post_delta = pre_post_stats.get(
                    position.id, (0, Decimal("0"), Decimal("0"))
                )
                full_trade_history = (
                    pre_buy_count > 0
                    and pre_net_qty >= snap_qty.value
                    and summary.distinct_currencies == 1
                    and summary.currency is not None
                )
                if full_trade_history:
                    assert summary.currency is not None
                    qty = Quantity(
                        max(summary.net_qty if hasattr(summary, "net_qty") else summary.net_quantity, Decimal("0")),
                        PORTFOLIO_QUANTITY_UNIT,
                    ).quantize()
                    cost_money = Money(
                        Decimal("0.00") if qty.is_zero() else max(summary.net_cost, Decimal("0.00")),
                        Currency.of(summary.currency),
                    )
                    cost_rate_date = position.acquisition_date
                else:
                    qty = Quantity(max(snap_qty.value + post_delta, Decimal("0")), PORTFOLIO_QUANTITY_UNIT).quantize()
                    if (
                        summary.buy_count > 0
                        and summary.distinct_currencies == 1
                        and summary.currency
                        and not qty.is_zero()
                        and summary.net_quantity >= qty.value
                    ):
                        cost_money = Money(summary.net_cost, Currency.of(summary.currency))
                        cost_rate_date = position.acquisition_date
                    elif post_delta == Decimal("0"):
                        cost_money = _atomic_snapshot_cost_money(snapshot, qty)
                        cost_rate_date = snapshot.snapshot_date if cost_money is not None else position.acquisition_date
                    else:
                        cost_money = None
                        cost_rate_date = snapshot.snapshot_date
                disposal_dt = summary.max_trade_date

            status = PositionStatus.DISPOSED if qty.is_zero() else PositionStatus.ACTIVE
            disposal_date = disposal_dt if status == PositionStatus.DISPOSED else None
        elif summary is not None and summary.buy_count > 0:
            qty = Quantity(max(summary.net_quantity, Decimal("0")), PORTFOLIO_QUANTITY_UNIT).quantize()
            status = PositionStatus.DISPOSED if qty.is_zero() else PositionStatus.ACTIVE
            disposal_date = summary.max_trade_date if status == PositionStatus.DISPOSED else None
            if summary.distinct_currencies == 1 and summary.currency:
                cost_money = Money(
                    Decimal("0.00") if qty.is_zero() else max(summary.net_cost, Decimal("0.00")),
                    Currency.of(summary.currency),
                )
            else:
                cost_money = None
            cost_rate_date = position.acquisition_date
        else:
            if summary is not None and summary.sell_count > 0:
                continue
            if _position_has_any_atomic_snapshot(
                position, account_names, managed_by_asset, any_atomic_pairs, any_atomic_assets
            ):
                continue
            if not (
                position.acquisition_date <= as_of_date
                and (position.disposal_date is None or position.disposal_date > as_of_date)
                and position.quantity > Decimal("0")
            ):
                continue
            qty = position.quantity_qty.quantize()
            status = PositionStatus.ACTIVE
            disposal_date = None
            cost_money = position.cost_basis_money
            cost_rate_date = position.acquisition_date

        if status == PositionStatus.DISPOSED and not include_disposed:
            continue

        resolved.append(
            PointInTimePositionFact(
                position=position,
                account_name=account_names.get(position.account_id),
                quantity=qty,
                cost_money=cost_money,
                cost_rate_date=cost_rate_date,
                status=status,
                disposal_date=disposal_date,
                snapshot=snapshot,
                recorded_summary=recorded_cost,
                lot_quantity=lot_quantity,
            )
        )

    return resolved


async def list_point_in_time_valued_positions(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    base_currency: str | None = None,
    include_disposed: bool = False,
) -> list[ValuedPointInTimePosition]:
    """Return active 3-tier point-in-time positions valued in ``base_currency`` without N+1 queries."""
    resolved = await resolve_point_in_time_positions(
        db,
        user_id,
        as_of_date=as_of_date,
        include_disposed=include_disposed,
    )
    if not resolved:
        return []

    resolved_base = require_base_currency(base_currency)
    asset_ids = {item.position.asset_identifier for item in resolved}
    synced_prices = await _batch_latest_synced_stock_prices(db, asset_ids, as_of_date)
    need_extra_pricing = any(
        item.snapshot is None and item.position.asset_identifier.strip().upper() not in synced_prices
        for item in resolved
    )
    overrides = await _batch_manual_overrides(db, user_id, asset_ids, as_of_date) if need_extra_pricing else {}
    trade_price_pos_ids = (
        {
            item.position.id
            for item in resolved
            if item.snapshot is None
            and item.position.asset_identifier not in overrides
            and item.position.asset_identifier.strip().upper() not in synced_prices
        }
        if need_extra_pricing
        else set()
    )
    trade_prices = (
        await _batch_latest_trade_prices(db, user_id, trade_price_pos_ids, as_of_date) if trade_price_pos_ids else {}
    )

    valued_inputs: list[tuple[PointInTimePositionFact, Money]] = []
    fx_pairs: list[tuple[str, str, date, date | None, date | None]] = []
    for item in resolved:
        if item.quantity.is_zero():
            continue
        pos = item.position
        override_price = overrides.get(pos.asset_identifier)
        synced_price = synced_prices.get(pos.asset_identifier.strip().upper())
        trade_price = trade_prices.get(pos.id)

        native_money: Money | None = None
        if override_price is not None:
            native_money = UnitPrice(override_price, Currency.of(pos.currency), PORTFOLIO_QUANTITY_UNIT) * item.quantity
        elif synced_price is not None:
            native_money = (
                UnitPrice(synced_price.price, Currency.of(synced_price.currency), PORTFOLIO_QUANTITY_UNIT)
                * item.quantity
            )
        elif item.snapshot is not None:
            snap_unit = _atomic_snapshot_unit_price(item.snapshot)
            native_money = (
                UnitPrice(snap_unit, Currency.of(item.snapshot.currency), PORTFOLIO_QUANTITY_UNIT) * item.quantity
            )
        elif trade_price is not None:
            native_money = (
                UnitPrice(trade_price[0], Currency.of(trade_price[1]), PORTFOLIO_QUANTITY_UNIT) * item.quantity
            )

        if native_money is None:
            continue
        if normalize_currency_code(native_money.currency.code) != resolved_base:
            fx_pairs.append((native_money.currency.code, resolved_base, as_of_date, None, None))
        valued_inputs.append((item, native_money))

    fx_rates = PrefetchedFxRates(lazy_load=False, derive_stored=True)
    await fx_rates.prefetch(db, fx_pairs)

    return [
        ValuedPointInTimePosition(
            fact=item,
            native_market_value=native_money,
            base_market_value=_convert_amount_with_prefetched(
                native_money.amount,
                native_money.currency.code,
                resolved_base,
                as_of_date,
                fx_rates,
            ),
        )
        for item, native_money in valued_inputs
    ]


async def _batch_recorded_positions_summary(
    db: AsyncSession,
    user_id: UUID,
    position_ids: set[UUID],
    *,
    as_of_date: date | None = None,
) -> dict[UUID, _RecordedPositionCost]:
    """Return recorded net BUY-less-SELL cost, net open quantity, and trade currency per position."""
    if not position_ids:
        return {}
    signed_cost = case(
        (InvestmentTransaction.transaction_type == InvestmentTransactionType.BUY, InvestmentTransaction.cost_basis),
        else_=-InvestmentTransaction.cost_basis,
    )
    signed_qty = case(
        (InvestmentTransaction.transaction_type == InvestmentTransactionType.BUY, InvestmentTransaction.quantity),
        else_=-InvestmentTransaction.quantity,
    )
    filters = [
        InvestmentTransaction.user_id == user_id,
        InvestmentTransaction.position_id.in_(position_ids),
        InvestmentTransaction.transaction_type.in_((InvestmentTransactionType.BUY, InvestmentTransactionType.SELL)),
    ]
    if as_of_date is not None:
        filters.append(InvestmentTransaction.transaction_date <= as_of_date)

    rows = (
        await db.execute(
            select(
                InvestmentTransaction.position_id,
                func.sum(signed_cost),
                func.sum(signed_qty),
                func.min(InvestmentTransaction.currency),
                func.count(func.distinct(InvestmentTransaction.currency)),
            )
            .where(*filters)
            .group_by(InvestmentTransaction.position_id)
            .having(func.count().filter(InvestmentTransaction.transaction_type == InvestmentTransactionType.BUY) > 0)
        )
    ).all()
    return {
        position_id: _RecordedPositionCost(
            net_cost=to_money(total_cost),
            net_quantity=Quantity(total_qty or Decimal("0"), PORTFOLIO_QUANTITY_UNIT).quantize().value,
            currency=tx_currency,
            distinct_currencies=int(distinct_ccy or 0),
        )
        for position_id, total_cost, total_qty, tx_currency, distinct_ccy in rows
        if position_id is not None
    }


def _resolve_position_cost_money(
    position: ManagedPosition,
    target_quantity: Quantity,
    recorded_summary: dict[UUID, _RecordedPositionCost],
    *,
    fallback_to_position: bool,
) -> Money | None:
    """Resolve authoritative purchase cost only when open recorded quantity covers position quantity (#2922)."""
    recorded = recorded_summary.get(position.id)
    if recorded is None:
        return position.cost_basis_money if fallback_to_position else None
    if recorded.distinct_currencies != 1 or not recorded.currency:
        return None
    if (
        not target_quantity.is_zero()
        and Quantity(recorded.net_quantity, PORTFOLIO_QUANTITY_UNIT).quantize() < target_quantity
    ):
        return None
    return Money(recorded.net_cost, Currency.of(recorded.currency))


async def _batch_managed_positions_by_asset(
    db: AsyncSession,
    user_id: UUID,
    asset_identifiers: set[str],
) -> dict[str, list[ManagedPosition]]:
    """Load managed positions grouped by asset_identifier for snapshot reconciliation."""
    if not asset_identifiers:
        return {}
    rows = (
        await db.scalars(
            select(ManagedPosition)
            .where(
                ManagedPosition.user_id == user_id,
                ManagedPosition.asset_identifier.in_(asset_identifiers),
            )
            .order_by(ManagedPosition.asset_identifier, ManagedPosition.id)
        )
    ).all()
    grouped: dict[str, list[ManagedPosition]] = {}
    for position in rows:
        grouped.setdefault(position.asset_identifier, []).append(position)
    return grouped


def _resolve_managed_position_for_snapshot(
    snapshot: AtomicPositionFact,
    positions: Sequence[ManagedPosition],
    account_names: dict[UUID, str],
) -> ManagedPosition | None:
    """Resolve the reconciled ManagedPosition for an AtomicPosition without DB access."""
    if not positions:
        return None
    broker = (snapshot.broker or "").strip().lower()
    if broker:
        for position in positions:
            metadata_broker = str((position.position_metadata or {}).get("broker", "")).strip().lower()
            account_name = (account_names.get(position.account_id) or "").strip().lower()
            if metadata_broker == broker or account_name == broker:
                return position
    return next((p for p in positions if p.status == PositionStatus.ACTIVE), positions[0])


def _build_holding_response(
    *,
    position: ManagedPosition,
    user_id: UUID,
    asset_identifier: str,
    quantity: Decimal,
    converted_value: Money,
    converted_cost: Money | None,
    unrealized_pnl: Money | None,
    unrealized_pnl_ratio: Ratio | None,
    cost_money: Money | None,
    disposal_date: date | None,
    status: PositionStatus,
    account_names: dict[UUID, str],
    atomic: AtomicPositionFact | None,
    verification_state: PortfolioVerificationState = PortfolioVerificationState.SNAPSHOT_ONLY,
) -> HoldingResponse:
    """Construct a HoldingResponse from already-converted values and metadata."""
    return HoldingResponse(
        id=position.id,
        user_id=user_id,
        account_id=position.account_id,
        asset_identifier=asset_identifier,
        quantity=quantity,
        cost_basis=converted_cost.amount if converted_cost is not None else None,
        market_value=converted_value.amount,
        unrealized_pnl=unrealized_pnl.amount if unrealized_pnl is not None else None,
        unrealized_pnl_percent=unrealized_pnl_ratio.to_percent() if unrealized_pnl_ratio is not None else None,
        currency=converted_value.currency.code,
        native_cost_basis=cost_money.amount if cost_money is not None else None,
        native_currency=cost_money.currency.code
        if cost_money is not None
        else normalize_currency_code(position.currency),
        acquisition_date=position.acquisition_date,
        disposal_date=disposal_date,
        status=status,
        cost_basis_method=position.cost_basis_method,
        verification_state=verification_state,
        account_name=account_names.get(position.account_id),
        asset_type=atomic.asset_type if atomic else None,
        sector=atomic.sector if atomic else None,
        geography=atomic.geography if atomic else None,
        provenance=_derive_provenance(atomic.source_documents) if atomic else None,
    )


class PortfolioService:
    """Service for managing portfolio holdings and P&L calculations."""

    @staticmethod
    def _current_positions_query(user_id: UUID, *, include_disposed: bool):
        query = select(ManagedPosition).where(ManagedPosition.user_id == user_id)
        if not include_disposed:
            query = query.where(ManagedPosition.status == PositionStatus.ACTIVE)
        return query

    async def get_holdings(
        self,
        db: AsyncSession,
        user_id: UUID,
        as_of_date: date | None = None,
        include_disposed: bool = False,
        warnings: list[dict[str, str]] | None = None,
        *,
        base_currency: str | None = None,
    ) -> Sequence[HoldingResponse]:
        """Return portfolio holdings summary with market values and unrealized P&L."""
        if as_of_date is not None:
            return await self._get_snapshot_holdings(
                db,
                user_id=user_id,
                as_of_date=as_of_date,
                include_disposed=include_disposed,
                warnings=warnings,
                base_currency=base_currency,
            )

        eval_date = await self._default_holdings_eval_date(db, user_id)
        positions_query = (
            select(
                ManagedPosition,
                account_name_scalar_subquery(ManagedPosition.account_id, user_id=user_id),
            )
            .where(
                ManagedPosition.user_id == user_id,
                *(() if include_disposed else (ManagedPosition.status == PositionStatus.ACTIVE,)),
            )
            .order_by(ManagedPosition.asset_identifier, ManagedPosition.id)
        )
        rows = (await db.execute(positions_query)).all()
        if not rows:
            raise PortfolioNotFoundError(f"No holdings found for user {user_id}")
        positions = [position for position, _ in rows]
        account_names = {position.account_id: name for position, name in rows if name is not None}
        return await self._materialize_current_holdings(
            db,
            user_id,
            positions,
            eval_date=eval_date,
            base_currency=base_currency,
            account_names=account_names,
        )

    async def get_holdings_page(
        self,
        db: AsyncSession,
        user_id: UUID,
        as_of_date: date | None = None,
        include_disposed: bool = False,
        warnings: list[dict[str, str]] | None = None,
        *,
        limit: int,
        offset: int,
        base_currency: str | None = None,
    ) -> tuple[list[HoldingResponse], int]:
        """Return one paginated slice of holdings and the total matching count."""
        if as_of_date is not None:
            all_holdings = list(
                await self._get_snapshot_holdings(
                    db,
                    user_id=user_id,
                    as_of_date=as_of_date,
                    include_disposed=include_disposed,
                    warnings=warnings,
                    base_currency=base_currency,
                )
            )
            return all_holdings[offset : offset + limit], len(all_holdings)

        eval_date = await self._default_holdings_eval_date(db, user_id)
        positions, total = await paginate(
            db,
            self._current_positions_query(user_id, include_disposed=include_disposed),
            limit=limit,
            offset=offset,
            order_by=(ManagedPosition.asset_identifier, ManagedPosition.id),
        )
        if total == 0:
            raise PortfolioNotFoundError(f"No holdings found for user {user_id}")
        if not positions:
            return [], total
        return (
            await self._materialize_current_holdings(
                db, user_id, positions, eval_date=eval_date, base_currency=base_currency
            ),
            total,
        )

    async def _materialize_current_holdings(
        self,
        db: AsyncSession,
        user_id: UUID,
        positions: Sequence[ManagedPosition],
        *,
        eval_date: date,
        base_currency: str | None,
        account_names: dict[UUID, str] | None = None,
    ) -> list[HoldingResponse]:
        if account_names is None:
            account_names = await _account_names_by_id(db, user_id, {p.account_id for p in positions})
        resolved_base = require_base_currency(base_currency)
        asset_identifiers = {p.asset_identifier for p in positions}

        overrides = await _batch_manual_overrides(db, user_id, asset_identifiers, eval_date)
        synced_prices = await _batch_latest_synced_stock_prices(db, asset_identifiers, eval_date)
        latest_atomics = await _batch_latest_atomic_positions(
            db, user_id, asset_identifiers, max_snapshot_date=eval_date
        )
        position_ids = {p.id for p in positions}
        missing_price_ids = {
            p.id
            for p in positions
            if p.asset_identifier not in overrides
            and p.asset_identifier.strip().upper() not in synced_prices
            and p.asset_identifier not in latest_atomics
        }
        trade_prices = (
            await _batch_latest_trade_prices(db, user_id, missing_price_ids, eval_date) if missing_price_ids else {}
        )
        recorded_summary = await _batch_recorded_positions_summary(db, user_id, position_ids)

        cost_by_position: dict[UUID, Money | None] = {}
        cost_date_by_position: dict[UUID, date] = {}
        fx_pairs: list[tuple[str, str, date, date | None, date | None]] = []
        for position in positions:
            asset = position.asset_identifier
            override_price = overrides.get(asset)
            synced_price = synced_prices.get(asset.strip().upper()) if override_price is None else None
            latest_atomic = latest_atomics.get(asset)
            trade_price = trade_prices.get(position.id)
            if override_price is None and synced_price is None and latest_atomic is None and trade_price is None:
                raise AssetNotFoundError(f"No price data available for {asset} on {eval_date}")

            if synced_price is not None and synced_price.currency != position.currency:
                fx_pairs.append((synced_price.currency, position.currency, eval_date, None, None))
            elif (
                override_price is None
                and synced_price is None
                and latest_atomic is None
                and trade_price is not None
                and trade_price[1] != position.currency
            ):
                fx_pairs.append((trade_price[1], position.currency, eval_date, None, None))
            if normalize_currency_code(position.currency) != resolved_base:
                fx_pairs.append((position.currency, resolved_base, eval_date, None, None))
            cost_money = _resolve_position_cost_money(
                position,
                position.quantity_qty.quantize(),
                recorded_summary,
                fallback_to_position=True,
            )
            cost_rate_date = position.acquisition_date
            if cost_money is None and latest_atomic is not None:
                cost_money = _atomic_snapshot_cost_money(latest_atomic, position.quantity_qty.quantize())
                if cost_money is not None:
                    cost_rate_date = latest_atomic.snapshot_date
            cost_by_position[position.id] = cost_money
            cost_date_by_position[position.id] = cost_rate_date
            if cost_money is not None and cost_money.currency.code != resolved_base:
                fx_pairs.append((cost_money.currency.code, resolved_base, cost_rate_date, None, None))

        fx_rates = PrefetchedFxRates(lazy_load=False, derive_stored=True)
        await fx_rates.prefetch(db, fx_pairs)

        holdings: list[HoldingResponse] = []
        for position in positions:
            asset = position.asset_identifier
            latest_atomic = latest_atomics.get(asset)
            if asset in overrides:
                latest_price = overrides[asset]
            elif (synced_price := synced_prices.get(asset.strip().upper())) is not None:
                latest_price = (
                    synced_price.price
                    if synced_price.currency == position.currency
                    else _convert_amount_with_prefetched(
                        synced_price.price,
                        synced_price.currency,
                        position.currency,
                        eval_date,
                        fx_rates,
                    )
                )
            elif latest_atomic is not None:
                latest_price = _atomic_snapshot_unit_price(latest_atomic)
            else:
                trade_unit_price, trade_ccy = trade_prices[position.id]
                latest_price = (
                    trade_unit_price
                    if trade_ccy == position.currency
                    else _convert_amount_with_prefetched(
                        trade_unit_price,
                        trade_ccy,
                        position.currency,
                        eval_date,
                        fx_rates,
                    )
                )

            position_quantity = position.quantity_qty.quantize()
            market_value = (
                UnitPrice(latest_price, Currency(position.currency), PORTFOLIO_QUANTITY_UNIT) * position_quantity
            )
            cost_money = cost_by_position[position.id]
            converted_value, converted_cost, unrealized_pnl, unrealized_pnl_ratio = _convert_pnl_with_prefetched(
                value=market_value,
                value_rate_date=eval_date,
                cost=cost_money,
                cost_rate_date=cost_date_by_position[position.id],
                target_currency=resolved_base,
                fx_rates=fx_rates,
            )
            recorded = recorded_summary.get(position.id)
            meta = position.position_metadata or {}
            has_snapshot = latest_atomic is not None or bool(meta.get("latest_snapshot_date"))
            raw_snap_qty = meta.get("latest_snapshot_quantity")
            snap_qty = (
                latest_atomic.quantity
                if latest_atomic is not None
                else (
                    Decimal(str(raw_snap_qty))
                    if raw_snap_qty is not None
                    else (position.quantity if has_snapshot else None)
                )
            )
            snap_ccy = (
                latest_atomic.currency if latest_atomic is not None else (position.currency if has_snapshot else None)
            )
            verdict = reconcile_position_and_lots(
                snapshot_quantity=snap_qty,
                snapshot_currency=snap_ccy,
                lot_quantity=recorded.net_quantity if recorded is not None else Decimal("0"),
                lot_cost_basis=cost_money.amount if cost_money is not None else None,
                lot_currency=recorded.currency if recorded is not None else None,
                has_snapshot=has_snapshot,
            )
            holdings.append(
                _build_holding_response(
                    position=position,
                    user_id=position.user_id,
                    asset_identifier=asset,
                    quantity=position.quantity,
                    converted_value=converted_value,
                    converted_cost=converted_cost,
                    unrealized_pnl=unrealized_pnl,
                    unrealized_pnl_ratio=unrealized_pnl_ratio,
                    cost_money=cost_money,
                    disposal_date=position.disposal_date,
                    status=position.status,
                    account_names=account_names,
                    atomic=latest_atomic,
                    verification_state=verdict.state,
                )
            )

        await db.flush()
        return holdings

    async def _get_snapshot_holdings(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        as_of_date: date,
        include_disposed: bool,
        warnings: list[dict[str, str]] | None = None,
        base_currency: str | None = None,
    ) -> Sequence[HoldingResponse]:
        """Return 3-tier point-in-time holdings (trades -> snapshots -> legacy positions)."""
        resolved_facts = await resolve_point_in_time_positions(
            db,
            user_id,
            as_of_date=as_of_date,
            include_disposed=include_disposed,
            warnings=warnings,
        )
        if not resolved_facts:
            raise PortfolioNotFoundError(f"No holdings found for user {user_id} as of {as_of_date}")

        resolved_base = require_base_currency(base_currency)
        asset_ids = {item.position.asset_identifier for item in resolved_facts}
        synced_prices = await _batch_latest_synced_stock_prices(db, asset_ids, as_of_date)
        has_non_snapshot = any(item.snapshot is None for item in resolved_facts)
        overrides = await _batch_manual_overrides(db, user_id, asset_ids, as_of_date) if has_non_snapshot else {}
        trade_price_ids = (
            {
                item.position.id
                for item in resolved_facts
                if item.snapshot is None
                and item.position.asset_identifier not in overrides
                and item.position.asset_identifier.strip().upper() not in synced_prices
            }
            if has_non_snapshot
            else set()
        )
        trade_prices = (
            await _batch_latest_trade_prices(db, user_id, trade_price_ids, as_of_date) if trade_price_ids else {}
        )

        valued: list[tuple[PointInTimePositionFact, Money, Money | None]] = []
        fx_pairs: list[tuple[str, str, date, date | None, date | None]] = []
        for item in resolved_facts:
            pos = item.position
            snapshot = item.snapshot
            qty = item.quantity
            override_price = overrides.get(pos.asset_identifier)
            synced_price = synced_prices.get(pos.asset_identifier.strip().upper()) if override_price is None else None
            trade_price = trade_prices.get(pos.id)

            if override_price is not None:
                market_money = UnitPrice(override_price, Currency(pos.currency), PORTFOLIO_QUANTITY_UNIT) * qty
            elif synced_price is not None and not qty.is_zero():
                market_money = (
                    UnitPrice(synced_price.price, Currency(synced_price.currency), PORTFOLIO_QUANTITY_UNIT) * qty
                )
            elif snapshot is not None:
                snap_qty = Quantity(snapshot.quantity, PORTFOLIO_QUANTITY_UNIT).quantize()
                if qty == snap_qty:
                    market_money = Money(snapshot.market_value, Currency(snapshot.currency))
                elif qty.is_zero():
                    market_money = Money.zero(Currency(snapshot.currency))
                else:
                    market_money = (
                        UnitPrice(
                            _atomic_snapshot_unit_price(snapshot), Currency(snapshot.currency), PORTFOLIO_QUANTITY_UNIT
                        )
                        * qty
                    )
            elif trade_price is not None:
                market_money = UnitPrice(trade_price[0], Currency(trade_price[1]), PORTFOLIO_QUANTITY_UNIT) * qty
            else:
                if pos.cost_basis_money is not None and not pos.quantity_qty.is_zero() and not qty.is_zero():
                    unit_cost_px = pos.cost_basis_money.amount / pos.quantity_qty.value
                    market_money = UnitPrice(unit_cost_px, pos.cost_basis_money.currency, PORTFOLIO_QUANTITY_UNIT) * qty
                else:
                    raise AssetNotFoundError(f"No price data available for {pos.asset_identifier} on {as_of_date}")

            cost_money = item.cost_money
            if market_money.currency.code != resolved_base:
                fx_pairs.append((market_money.currency.code, resolved_base, as_of_date, None, None))
            if cost_money is not None and cost_money.currency.code != resolved_base:
                fx_pairs.append((cost_money.currency.code, resolved_base, item.cost_rate_date, None, None))
            valued.append((item, market_money, cost_money))

        fx_rates = PrefetchedFxRates(lazy_load=False, derive_stored=True)
        await fx_rates.prefetch(db, fx_pairs)

        account_names = {
            item.position.account_id: item.account_name for item in resolved_facts if item.account_name is not None
        }
        holdings: list[HoldingResponse] = []
        for item, market_money, cost_money in valued:
            pos = item.position
            snapshot = item.snapshot
            converted_market_value, converted_cost_basis, unrealized_pnl, unrealized_pnl_ratio = (
                _convert_pnl_with_prefetched(
                    value=market_money,
                    value_rate_date=as_of_date,
                    cost=cost_money,
                    cost_rate_date=item.cost_rate_date,
                    target_currency=resolved_base,
                    fx_rates=fx_rates,
                )
            )
            recorded = item.recorded_summary
            verdict = reconcile_position_and_lots(
                snapshot_quantity=snapshot.quantity if snapshot is not None else item.quantity.value,
                snapshot_currency=snapshot.currency if snapshot is not None else pos.currency,
                lot_quantity=item.lot_quantity,
                lot_cost_basis=cost_money.amount if cost_money is not None else None,
                lot_currency=recorded.currency if recorded is not None else None,
                has_snapshot=snapshot is not None,
            )
            holdings.append(
                _build_holding_response(
                    position=pos,
                    user_id=user_id,
                    asset_identifier=pos.asset_identifier,
                    quantity=item.quantity.value,
                    converted_value=converted_market_value,
                    converted_cost=converted_cost_basis,
                    unrealized_pnl=unrealized_pnl,
                    unrealized_pnl_ratio=unrealized_pnl_ratio,
                    cost_money=cost_money,
                    disposal_date=item.disposal_date,
                    status=item.status,
                    account_names=account_names,
                    atomic=snapshot,
                    verification_state=verdict.state,
                )
            )

        await db.flush()
        return holdings

    async def get_portfolio_summary(
        self,
        db: AsyncSession,
        user_id: UUID,
        as_of_date: date | None = None,
        *,
        base_currency: str | None = None,
    ) -> PortfolioSummaryResponse:
        """Return overall portfolio summary including market value, cost basis, and P&L."""
        holdings = await self.get_holdings(db, user_id, as_of_date, include_disposed=True, base_currency=base_currency)
        active_holdings = [h for h in holdings if h.status == PositionStatus.ACTIVE]
        total_market_value = sum((h.market_value for h in active_holdings), Decimal("0"))
        # A total over an unknown cost is unknown: one position without a recorded purchase empties the totals (#2920).
        without_cost_count = sum(1 for h in active_holdings if h.cost_basis is None or h.unrealized_pnl is None)
        cost_known = without_cost_count == 0
        total_cost_basis = sum((h.cost_basis or Decimal("0") for h in active_holdings), Decimal("0"))
        total_unrealized_pnl = sum((h.unrealized_pnl or Decimal("0") for h in active_holdings), Decimal("0"))
        active_count = len(active_holdings)
        net_pnl_ratio = Ratio.fraction_or_zero(total_unrealized_pnl, total_cost_basis)
        effective_eval_date = as_of_date or await self._default_holdings_eval_date(db, user_id)
        currency = (
            active_holdings[0].currency
            if active_holdings
            else (holdings[0].currency if holdings else require_base_currency(base_currency))
        )
        realized_by_asset, _ = await self.get_realized_pnl_by_asset(
            db,
            user_id,
            start_date=date.min,
            end_date=effective_eval_date,
            target_currency=currency,
        )
        total_realized_pnl = to_money(sum(realized_by_asset.values(), Decimal("0.00")))
        realized_pct = (
            Ratio.fraction_or_zero(total_realized_pnl, total_cost_basis).to_percent()
            if cost_known and total_cost_basis > Decimal("0")
            else Ratio.zero().to_percent()
        )
        net_pnl_value = to_money(total_unrealized_pnl + total_realized_pnl) if cost_known else None
        net_pnl_pct = (
            Ratio.fraction_or_zero(net_pnl_value, total_cost_basis).to_percent() if net_pnl_value is not None else None
        )
        return PortfolioSummaryResponse(
            total_market_value=to_money(total_market_value),
            total_cost_basis=to_money(total_cost_basis) if cost_known else None,
            total_unrealized_pnl=to_money(total_unrealized_pnl) if cost_known else None,
            total_unrealized_pnl_percent=net_pnl_ratio.to_percent() if cost_known else None,
            total_realized_pnl=total_realized_pnl,
            total_realized_pnl_percent=realized_pct,
            net_pnl=net_pnl_value,
            net_pnl_percent=net_pnl_pct,
            positions_without_cost_count=without_cost_count,
            holdings_count=len(holdings),
            active_positions_count=active_count,
            disposed_positions_count=len(holdings) - active_count,
            currency=currency,
        )

    async def _get_latest_price(
        self,
        db: AsyncSession,
        position: ManagedPosition,
        eval_date: date,
        user_id: UUID,
    ) -> Decimal:
        """Resolve per-unit price in position currency (override > synced price > snapshot)."""
        override_price = await get_manual_override_price_on_date(
            db,
            user_id=user_id,
            asset_identifier=position.asset_identifier,
            price_date=eval_date,
        )
        if override_price is not None:
            return override_price

        synced_price = await self._get_latest_synced_stock_price(db, position.asset_identifier, eval_date)
        if synced_price is not None:
            if synced_price.currency == position.currency:
                return synced_price.price
            return await convert_amount(
                db,
                amount=synced_price.price,
                currency=synced_price.currency,
                target_currency=position.currency,
                rate_date=eval_date,
                lazy_load=False,
                derive_stored=True,
            )

        snapshot = await get_latest_atomic_position_for_asset(
            db,
            user_id,
            position.asset_identifier,
            as_of_date=eval_date,
        )
        if snapshot:
            return _atomic_snapshot_unit_price(snapshot)

        trade_txn = await db.scalar(
            select(InvestmentTransaction)
            .where(
                InvestmentTransaction.user_id == user_id,
                InvestmentTransaction.position_id == position.id,
                InvestmentTransaction.transaction_date <= eval_date,
                InvestmentTransaction.unit_price.is_not(None),
                InvestmentTransaction.unit_price > 0,
            )
            .order_by(InvestmentTransaction.transaction_date.desc(), InvestmentTransaction.created_at.desc())
            .limit(1)
        )
        if trade_txn is not None and trade_txn.unit_price is not None:
            if trade_txn.currency == position.currency:
                return Decimal(trade_txn.unit_price)
            return await convert_amount(
                db,
                amount=Decimal(trade_txn.unit_price),
                currency=trade_txn.currency,
                target_currency=position.currency,
                rate_date=eval_date,
                lazy_load=False,
                derive_stored=True,
            )

        raise AssetNotFoundError(f"No price data available for {position.asset_identifier} on {eval_date}")

    async def _get_latest_synced_stock_price(
        self,
        db: AsyncSession,
        asset_identifier: str,
        eval_date: date,
    ) -> StockPriceFact | None:
        """Return the latest synced daily stock price on or before eval_date."""
        return await get_latest_synced_stock_price(db, symbol=asset_identifier, as_of_date=eval_date)

    async def _default_holdings_eval_date(self, db: AsyncSession, user_id: UUID) -> date:
        """Use today unless the latest imported portfolio snapshot or trade is newer."""
        row = (
            await db.execute(
                select(
                    atomic_position_max_snapshot_date_scalar(user_id),
                    select(func.max(InvestmentTransaction.transaction_date))
                    .where(InvestmentTransaction.user_id == user_id)
                    .scalar_subquery(),
                )
            )
        ).one()
        candidates = [d for d in row if d is not None]
        latest = max(candidates) if candidates else None
        today = date.today()
        return latest if latest and latest > today else today

    async def get_realized_pnl_by_asset(
        self,
        db: AsyncSession,
        user_id: UUID,
        *,
        start_date: date,
        end_date: date,
        target_currency: str,
    ) -> tuple[dict[str, Decimal], set[str]]:
        """Return per-asset realized P&L and source refs from SELL transactions in [start_date, end_date]."""
        txns = (
            await db.scalars(
                select(InvestmentTransaction).where(
                    InvestmentTransaction.user_id == user_id,
                    InvestmentTransaction.transaction_type == InvestmentTransactionType.SELL,
                    InvestmentTransaction.transaction_date >= start_date,
                    InvestmentTransaction.transaction_date <= end_date,
                )
            )
        ).all()
        target_code = normalize_currency_code(target_currency)
        fx_pairs: list[tuple[str, str, date, date | None, date | None]] = [
            (txn.currency, target_code, txn.transaction_date, None, None)
            for txn in txns
            if normalize_currency_code(txn.currency) != target_code
        ]
        fx_rates = PrefetchedFxRates(lazy_load=False, derive_stored=True)
        await fx_rates.prefetch(db, fx_pairs)

        by_asset: dict[str, Decimal] = {}
        source_refs: set[str] = set()
        for txn in txns:
            amount = _convert_amount_with_prefetched(
                txn.realized_pnl or Decimal("0.00"),
                txn.currency,
                target_code,
                txn.transaction_date,
                fx_rates,
            )
            by_asset[txn.asset_identifier] = by_asset.get(txn.asset_identifier, Decimal("0.00")) + amount
            if txn.journal_entry_id:
                source_refs.add(f"journal_entry:{txn.journal_entry_id}")
            if txn.source_id:
                source_refs.add(f"investment_transaction_source:{txn.source_id}")
        return by_asset, source_refs

    async def get_dividend_income_by_asset(
        self,
        db: AsyncSession,
        user_id: UUID,
        *,
        start_date: date,
        end_date: date,
        target_currency: str,
    ) -> dict[str, Decimal]:
        """Return per-asset dividend income in [start_date, end_date] converted at payment date."""
        rows = (
            await db.execute(
                select(DividendIncome, ManagedPosition)
                .join(ManagedPosition, DividendIncome.position_id == ManagedPosition.id)
                .where(
                    DividendIncome.user_id == user_id,
                    ManagedPosition.user_id == user_id,
                    DividendIncome.payment_date >= start_date,
                    DividendIncome.payment_date <= end_date,
                )
            )
        ).all()
        target_code = normalize_currency_code(target_currency)
        fx_pairs: list[tuple[str, str, date, date | None, date | None]] = [
            (str(dividend.currency), target_code, dividend.payment_date, None, None)
            for dividend, _ in rows
            if normalize_currency_code(str(dividend.currency)) != target_code
        ]
        fx_rates = PrefetchedFxRates(lazy_load=False, derive_stored=True)
        await fx_rates.prefetch(db, fx_pairs)

        by_asset: dict[str, Decimal] = {}
        for dividend, position in rows:
            amount = _convert_amount_with_prefetched(
                dividend.amount,
                dividend.currency,
                target_code,
                dividend.payment_date,
                fx_rates,
            )
            by_asset[position.asset_identifier] = by_asset.get(position.asset_identifier, Decimal("0.00")) + amount
        return by_asset

    async def get_portfolio_summary_dashboard(
        self,
        db: AsyncSession,
        user_id: UUID,
        as_of_date: date | None = None,
        *,
        base_currency: str | None = None,
    ) -> PortfolioSummaryDashboardResponse:
        """Build the portfolio summary dashboard with YTD realized P&L and dividend income."""
        report_date = as_of_date or date.today()
        resolved_base = require_base_currency(base_currency)
        try:
            summary = await self.get_portfolio_summary(
                db=db, user_id=user_id, as_of_date=as_of_date, base_currency=resolved_base
            )
        except (PortfolioNotFoundError, AssetNotFoundError):
            z = Decimal("0.00")
            return PortfolioSummaryDashboardResponse(
                total_market_value=z,
                total_cost_basis=z,
                total_unrealized_pnl=z,
                total_unrealized_pnl_percent=z,
                total_realized_pnl=z,
                total_realized_pnl_percent=z,
                net_pnl=z,
                net_pnl_percent=z,
                holdings_count=0,
                active_positions_count=0,
                disposed_positions_count=0,
                currency=resolved_base,
                realized_pnl_ytd=z,
                dividend_income_ytd=z,
            )

        year_start = date(report_date.year, 1, 1)
        summary_currency = summary.currency.upper()
        realized_by_asset, _ = await self.get_realized_pnl_by_asset(
            db, user_id, start_date=year_start, end_date=report_date, target_currency=summary_currency
        )
        dividend_by_asset = await self.get_dividend_income_by_asset(
            db, user_id, start_date=year_start, end_date=report_date, target_currency=summary_currency
        )
        dividend_total = sum(dividend_by_asset.values(), Decimal("0.00"))
        if dividend_total == Decimal("0.00"):
            rows = await list_dividend_income_lines(
                db,
                user_id=user_id,
                start_date=year_start,
                end_date=report_date,
            )
            fx_pairs: list[tuple[str, str, date, date | None, date | None]] = [
                (
                    normalize_currency_code(str(row.line_currency or row.account_currency or summary_currency)),
                    summary_currency,
                    row.entry_date,
                    None,
                    None,
                )
                for row in rows
                if normalize_currency_code(str(row.line_currency or row.account_currency or summary_currency))
                != summary_currency
            ]
            fx_rates = PrefetchedFxRates(lazy_load=False, derive_stored=True)
            await fx_rates.prefetch(db, fx_pairs)
            for row in rows:
                ccy = (row.line_currency or row.account_currency or summary_currency).upper()
                amt = row.amount if row.direction == Direction.CREDIT else -row.amount
                dividend_total += _convert_amount_with_prefetched(amt, ccy, summary_currency, row.entry_date, fx_rates)
            dividend_total = max(dividend_total, Decimal("0.00"))

        return PortfolioSummaryDashboardResponse(
            **summary.model_dump(),
            realized_pnl_ytd=to_money(sum(realized_by_asset.values(), Decimal("0.00"))),
            dividend_income_ytd=to_money(dividend_total),
        )


portfolio_service = PortfolioService()
