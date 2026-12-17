"""Portfolio performance metrics service - XIRR, TWR, MWR calculations.

Moved from ``services/performance.py`` (#1643, standard-preserving move):
the error classes now live in ``base/errors.py`` and FX conversion goes
through ``pricing``'s published ``convert_amount``.
"""

from datetime import date, timedelta
from decimal import Decimal, localcontext
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.ratio import Ratio
from src.extraction import AtomicPositionFact, list_latest_atomic_positions_by_asset_broker
from src.observability import get_logger
from src.platform import require_base_currency
from src.portfolio.base.errors import InsufficientDataError, XIRRCalculationError
from src.portfolio.orm.portfolio import DividendIncome, InvestmentTransaction, InvestmentTransactionType
from src.pricing import convert_amount

logger = get_logger(__name__)


async def batch_latest_atomic_positions(
    db: AsyncSession,
    user_id: UUID,
    asset_identifiers: list[str],
    as_of_date: date,
) -> dict[tuple[str, str | None], AtomicPositionFact]:
    """
    Batch-fetch the latest AtomicPosition for each (asset_identifier, broker) pair.

    Uses a window function (ROW_NUMBER) to find the most recent snapshot per
    (asset, broker), avoiding the N+1 pattern of querying one asset at a time.
    Partitioning by asset_identifier alone would collapse two different
    brokers' snapshots of the same ticker into one, silently dropping one
    broker's contribution to the caller's total (mirrors the partition key
    holdings.py:_get_snapshot_holdings already uses).

    Args:
        db: Database session
        user_id: User ID
        asset_identifiers: Asset identifiers to fetch (deduplicated internally)
        as_of_date: Fetch snapshots on or before this date

    Returns:
        dict mapping (asset_identifier, broker) -> latest AtomicPositionFact
    """
    rows = await list_latest_atomic_positions_by_asset_broker(
        db,
        user_id,
        asset_identifiers=asset_identifiers,
        as_of_date=as_of_date,
    )
    return {(row.asset_identifier, row.broker): row for row in rows}


async def calculate_xirr(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date | None = None,
    *,
    base_currency: str | None = None,
) -> Decimal:
    """
    Calculate XIRR (Extended Internal Rate of Return) for portfolio.

    XIRR is the annualized rate of return that makes NPV of all cash flows equal to zero.
    Formula: Sum of (cash_flow_i / (1 + xirr)^(days_i / 365)) = 0

    Args:
        db: Database session
        user_id: User ID
        as_of_date: Calculate as of this date (default: today)

    Returns:
        Decimal: Annualized return as percentage (e.g., 15.5 for 15.5%)

    Raises:
        InsufficientDataError: Need at least one cash flow and one position
        XIRRCalculationError: XIRR calculation failed to converge
    """
    if as_of_date is None:
        as_of_date = date.today()

    # Collect cash flows (transactions)
    dates: list[date] = []
    amounts: list[Decimal] = []

    # Get investment cash flows up to as_of_date. Bank atomic transactions are
    # general ledger cash movements and must not contaminate portfolio returns.
    query = select(InvestmentTransaction).where(
        InvestmentTransaction.user_id == user_id,
        InvestmentTransaction.transaction_date <= as_of_date,
    )
    result = await db.execute(query)
    transactions = result.scalars().all()
    resolved_base_currency = require_base_currency(base_currency)

    for txn in transactions:
        amount_base = await convert_amount(
            db,
            txn.gross_amount,
            txn.currency,
            resolved_base_currency,
            txn.transaction_date,
        )
        sign = -1 if txn.transaction_type == InvestmentTransactionType.BUY else 1
        dates.append(txn.transaction_date)
        amounts.append(amount_base * sign)

    total_value = await _get_portfolio_value(db, user_id, as_of_date, resolved_base_currency)

    if total_value > Decimal("0"):
        dates.append(as_of_date)
        amounts.append(total_value)

    # Need at least 2 data points (initial investment + current value)
    if len(dates) < 2:
        raise InsufficientDataError("Need at least one transaction and current portfolio value for XIRR calculation")

    # Pre-check cash flow signs and horizon so single-sign or <1-day inputs
    # fail cleanly before the Newton/bisection solver with zero logger.error noise.
    if not (any(a < Decimal("0") for a in amounts) and any(a > Decimal("0") for a in amounts)):
        raise XIRRCalculationError("XIRR requires at least one cash outflow and one cash inflow")

    # Convert dates to day offsets from first date
    first_date = min(dates)
    day_offsets = [(d - first_date).days for d in dates]
    if max(day_offsets) <= 0:
        raise XIRRCalculationError("XIRR requires cash flows spanning a non-zero time horizon")

    # Solve for XIRR using Newton's method with bisection fallback
    # XIRR formula: Sum of (cash_flow_i / (1 + xirr)^(days_i / 365)) = 0
    try:
        xirr = _xirr_newton(amounts, day_offsets, guess=Decimal("0.1"), max_iter=100, tolerance=Decimal("1e-6"))
        xirr_ratio = Ratio(xirr)
        return xirr_ratio.to_percent()
    except (ValueError, RuntimeError, ArithmeticError) as e:
        logger.error("XIRR calculation failed", error_type=type(e).__name__, cash_flow_count=len(dates))
        raise XIRRCalculationError(f"XIRR calculation failed to converge: {e}") from e


def _xirr_newton(amounts: list[Decimal], days: list[int], guess: Decimal, max_iter: int, tolerance: Decimal) -> Decimal:
    """
    Calculate XIRR using Newton's method with bisection fallback.

    Accepts Decimal parameters and returns a Decimal result without converting
    monetary cash flows to float.

    Args:
        amounts: Cash flow amounts (negative for outflows, positive for inflows)
        days: Day offsets from first date
        guess: Initial guess for XIRR (e.g., 0.1 for 10%)
        max_iter: Maximum iterations
        tolerance: Convergence tolerance

    Returns:
        Decimal: XIRR as decimal (e.g., 0.15 for 15%)
    Raises:
        ValueError: If calculation fails to converge or inputs are degenerate
    """
    if not amounts or len(amounts) != len(days):
        raise ValueError("Cash flows and day offsets must be non-empty and equal length")
    if not (any(a < Decimal("0") for a in amounts) and any(a > Decimal("0") for a in amounts)):
        raise ValueError("XIRR requires both positive and negative cash flows")
    if max(days) <= min(days):
        raise ValueError("XIRR requires a non-zero time horizon")

    rate = guess
    min_rate = Decimal("-0.999999")
    max_rate = Decimal("1e12")

    for _ in range(max_iter):
        base = Decimal("1") + rate
        if base <= Decimal("0"):
            break

        try:
            npv = sum(
                (cf / _decimal_power(base, Decimal(day) / Decimal("365")) for cf, day in zip(amounts, days)),
                Decimal("0"),
            )
            d_npv = sum(
                (
                    -(Decimal(day) / Decimal("365"))
                    * cf
                    / _decimal_power(base, (Decimal(day) / Decimal("365")) + Decimal("1"))
                    for cf, day in zip(amounts, days)
                ),
                Decimal("0"),
            )
        except (ArithmeticError, ValueError):
            break

        if abs(d_npv) < Decimal("1e-10"):
            break

        raw_delta = -npv / d_npv
        max_step = max(Decimal("10"), abs(rate) * Decimal("2"))
        if raw_delta > max_step:
            delta = max_step
        elif raw_delta < -max_step:
            delta = -max_step
        else:
            delta = raw_delta

        new_rate = rate + delta
        if new_rate <= Decimal("-1"):
            new_rate = max(min_rate, (rate + Decimal("-0.99")) / Decimal("2"))
        elif new_rate > max_rate:
            new_rate = max_rate

        if abs(new_rate - rate) < tolerance:
            return new_rate

        rate = new_rate
    return _xirr_bisection(amounts, days, max_iter=200, tolerance=tolerance)


def _decimal_power(base: Decimal, exponent: Decimal) -> Decimal:
    """Raise a positive Decimal base to a fractional Decimal exponent."""
    if base <= Decimal("0"):
        raise ValueError("XIRR rate must be greater than -100%")
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 34)
        return (base.ln() * exponent).exp()


def _xirr_bisection(amounts: list[Decimal], days: list[int], max_iter: int, tolerance: Decimal) -> Decimal:
    """
    Bisection fallback for XIRR when Newton's method fails to converge.

    Searches the range [-0.99, 10.0] (i.e., -99% to 1000% return).

    Args:
        amounts: Cash flow amounts
        days: Day offsets from first date
        max_iter: Maximum iterations
        tolerance: Convergence tolerance

    Returns:
        Decimal: XIRR as decimal

    Raises:
        ValueError: If no root found in search range
    """
    lo, hi = Decimal("-0.99"), Decimal("10.0")

    def npv(rate: Decimal) -> Decimal:
        base = Decimal("1") + rate
        return sum(
            (cf / _decimal_power(base, Decimal(day) / Decimal("365")) for cf, day in zip(amounts, days)),
            Decimal("0"),
        )

    npv_lo = npv(lo)
    npv_hi = npv(hi)

    if npv_lo * npv_hi > 0:
        raise ValueError(f"No root in [{lo}, {hi}]: NPV({lo})={npv_lo:.4f}, NPV({hi})={npv_hi:.4f}")
    for _ in range(max_iter):
        mid = (lo + hi) / Decimal("2")
        npv_mid = npv(mid)

        if abs(npv_mid) < tolerance or (hi - lo) / Decimal("2") < tolerance:
            return mid

        if npv_lo * npv_mid < 0:
            hi = mid
            npv_hi = npv_mid
        else:
            lo = mid
            npv_lo = npv_mid

    return (lo + hi) / Decimal("2")


async def calculate_time_weighted_return(
    db: AsyncSession,
    user_id: UUID,
    period_start: date,
    period_end: date,
    *,
    base_currency: str | None = None,
) -> Decimal:
    """
    Calculate Time-Weighted Return (TWR) for a period.

    TWR eliminates the effect of cash flows, measuring only investment performance.
    Formula: TWR = [(1 + R1) * (1 + R2) * ... * (1 + Rn)] - 1
    where R_i = (End_Value - Start_Value - Net_Cash_Flow) / Start_Value

    Args:
        db: Database session
        user_id: User ID
        period_start: Start date of period
        period_end: End date of period

    Returns:
        Decimal: Period return as percentage (e.g., 8.5 for 8.5%)

    Raises:
        InsufficientDataError: Need at least two position snapshots
    """
    resolved_twr_base = require_base_currency(base_currency)
    start_value = await _get_portfolio_value(db, user_id, period_start, resolved_twr_base)
    end_value = await _get_portfolio_value(db, user_id, period_end, resolved_twr_base)

    query = select(InvestmentTransaction).where(
        InvestmentTransaction.user_id == user_id,
        and_(
            InvestmentTransaction.transaction_date > period_start,
            InvestmentTransaction.transaction_date <= period_end,
        ),
    )
    result = await db.execute(query)
    transactions = result.scalars().all()

    net_cash_flow = Decimal("0")
    for txn in transactions:
        amount_base = await convert_amount(
            db,
            txn.gross_amount,
            txn.currency,
            resolved_twr_base,
            txn.transaction_date,
        )
        sign = 1 if txn.transaction_type == InvestmentTransactionType.BUY else -1
        net_cash_flow += amount_base * sign

    if start_value == Decimal("0"):
        raise InsufficientDataError("Cannot calculate TWR with zero starting value")

    # TWR = (End_Value - Start_Value - Net_Cash_Flow) / Start_Value
    # Simplified for single period (no sub-periods)
    gain = end_value - start_value - net_cash_flow
    twr_ratio = Ratio.fraction(gain, start_value)
    return twr_ratio.to_percent()


async def calculate_money_weighted_return(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date | None = None,
    *,
    base_currency: str | None = None,
) -> Decimal:
    """
    Calculate Money-Weighted Return (MWR) for portfolio.

    MWR is the internal rate of return (IRR) of all cash flows.
    This is an alias for XIRR - they are the same calculation.

    Args:
        db: Database session
        user_id: User ID
        as_of_date: Calculate as of this date (default: today)

    Returns:
        Decimal: Annualized return as percentage (e.g., 15.5 for 15.5%)

    Raises:
        InsufficientDataError: Need at least one cash flow and one position
        XIRRCalculationError: Calculation failed to converge
    """
    # MWR = XIRR (they are the same concept)
    return await calculate_xirr(db, user_id, as_of_date, base_currency=base_currency)


async def calculate_dividend_yield(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date | None = None,
    *,
    base_currency: str | None = None,
) -> Decimal:
    """
    Calculate trailing 12-month dividend yield.

    Formula: annual dividends / current portfolio value.
    """
    if as_of_date is None:
        as_of_date = date.today()

    period_start = as_of_date - timedelta(days=365)
    result = await db.execute(
        select(DividendIncome).where(
            DividendIncome.user_id == user_id,
            DividendIncome.payment_date > period_start,
            DividendIncome.payment_date <= as_of_date,
        )
    )
    dividends = result.scalars().all()
    resolved_div_base = require_base_currency(base_currency)

    annual_dividends = Decimal("0")
    for dividend in dividends:
        annual_dividends += await convert_amount(
            db,
            dividend.amount,
            dividend.currency,
            resolved_div_base,
            dividend.payment_date,
        )

    current_value = await _get_portfolio_value(db, user_id, as_of_date, resolved_div_base)
    if current_value == Decimal("0"):
        raise InsufficientDataError("Cannot calculate dividend yield with zero current portfolio value")

    dividend_yield_ratio = Ratio.fraction(annual_dividends, current_value)
    return dividend_yield_ratio.to_percent()


async def _get_portfolio_value(
    db: AsyncSession,
    user_id: UUID,
    as_of_date: date,
    base_currency: str | None = None,
) -> Decimal:
    """Get total portfolio value as of a specific date in base currency."""
    from src.portfolio.extension.holdings import list_point_in_time_valued_positions

    valued = await list_point_in_time_valued_positions(
        db,
        user_id,
        as_of_date=as_of_date,
        base_currency=base_currency,
    )
    return sum((item.base_market_value for item in valued), Decimal("0"))
