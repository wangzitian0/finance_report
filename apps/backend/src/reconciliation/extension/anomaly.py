"""Anomaly detection for reconciliation."""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import (
    AtomicOutflow,
    AtomicTransactionAnomalyMetrics,
    AtomicTransactionView,
    TransactionDirection,
    get_atomic_transaction_anomaly_metrics,
)
from src.reconciliation.base.recurring import HISTORY_DAYS, Charge, payee_key, recurring_departure
from src.reconciliation.extension.scoring import extract_merchant_tokens


@dataclass
class AnomalyResult:
    """Detected anomaly summary."""

    anomaly_type: str
    severity: str
    message: str


def _direction_key(direction: object) -> str:
    return str(direction.value if hasattr(direction, "value") else direction)


def build_anomaly_metrics_batch(
    transactions: Sequence[AtomicTransactionView],
) -> dict[UUID, AtomicTransactionAnomalyMetrics]:
    """Compute per-transaction anomaly metrics in memory from effective transactions (#3395)."""
    if not transactions:
        return {}

    by_ccy_dir: dict[tuple[str, str], list[AtomicTransactionView]] = {}
    by_ccy: dict[str, list[tuple[date, str]]] = {}
    token_by_id: dict[UUID, str | None] = {}
    needed_ccy_tokens: set[tuple[str, str]] = set()

    for txn in transactions:
        by_ccy_dir.setdefault((txn.currency, _direction_key(txn.direction)), []).append(txn)
        by_ccy.setdefault(txn.currency, []).append((txn.txn_date, (txn.description or "").casefold()))
        tokens = extract_merchant_tokens(txn.description)
        token_key = tokens[0].casefold() if tokens else None
        token_by_id[txn.id] = token_key
        if token_key is not None:
            needed_ccy_tokens.add((txn.currency, token_key))

    avg_by_id: dict[UUID, Decimal | None] = {}
    for group in by_ccy_dir.values():
        group.sort(key=lambda t: t.txn_date)
        dates = [t.txn_date for t in group]
        prefix: list[Decimal] = [Decimal("0")]
        for t in group:
            prefix.append(prefix[-1] + t.amount)
        for txn in group:
            lo = bisect_left(dates, txn.txn_date - timedelta(days=30))
            hi = bisect_right(dates, txn.txn_date)
            count = (hi - lo) - 1
            if count > 0:
                total = prefix[hi] - prefix[lo] - txn.amount
                avg_by_id[txn.id] = total / Decimal(count)
            else:
                avg_by_id[txn.id] = None

    for ccy_rows in by_ccy.values():
        ccy_rows.sort(key=lambda row: row[0])

    match_dates_by_ccy_token: dict[tuple[str, str], list[date]] = {
        (ccy, tok): [d for d, desc_cf in by_ccy[ccy] if tok in desc_cf] for ccy, tok in needed_ccy_tokens
    }

    outflows_by_payee: dict[tuple[str, str], list[AtomicOutflow]] = {}
    for txn in transactions:
        if _direction_key(txn.direction) == TransactionDirection.OUT.value and (key := payee_key(txn.description)):
            outflows_by_payee.setdefault((txn.currency, key), []).append(
                AtomicOutflow(txn.id, txn.txn_date, txn.amount, txn.description)
            )

    result: dict[UUID, AtomicTransactionAnomalyMetrics] = {}
    for txn in transactions:
        tok = token_by_id[txn.id]
        if tok is None:
            daily_count = 0
            history_count = 0
        else:
            match_dates = match_dates_by_ccy_token[(txn.currency, tok)]
            hi = bisect_right(match_dates, txn.txn_date)
            daily_count = hi - bisect_left(match_dates, txn.txn_date)
            history_count = hi - bisect_left(match_dates, txn.txn_date - timedelta(days=90))
        result[txn.id] = AtomicTransactionAnomalyMetrics(
            avg_amount=avg_by_id[txn.id],
            same_day_desc_count=daily_count,
            recent_desc_count=history_count,
            prior_outflows=tuple(outflows_by_payee.get((txn.currency, payee_key(txn.description)), ())),
        )
    return result


async def detect_anomalies(
    db: AsyncSession,
    txn: AtomicTransactionView,
    *,
    user_id: UUID,
    limit: int | None = None,
    offset: int = 0,
    metrics: AtomicTransactionAnomalyMetrics | None = None,
) -> list[AnomalyResult]:
    """Detect anomalies for a transaction."""
    anomalies: list[AnomalyResult] = []
    merchant_tokens = extract_merchant_tokens(txn.description)
    pattern: str | None = None
    if merchant_tokens:
        token = merchant_tokens[0]
        safe_token = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{safe_token}%"

    if metrics is None:
        metrics = await get_atomic_transaction_anomaly_metrics(
            db,
            user_id,
            txn_id=getattr(txn, "id", None),
            txn_date=txn.txn_date,
            currency=txn.currency,
            direction=txn.direction,
            description_pattern=pattern,
            outflows_since=txn.txn_date - timedelta(days=HISTORY_DAYS),
        )
    avg_amount = metrics.avg_amount if metrics.avg_amount is not None else Decimal("0")

    if avg_amount and txn.amount > avg_amount * Decimal("10"):
        anomalies.append(
            AnomalyResult(
                anomaly_type="LARGE_AMOUNT",
                severity="high",
                message="Amount is >10x 30-day average for this direction.",
            )
        )

    if pattern is not None:
        if metrics.same_day_desc_count > 5:
            anomalies.append(
                AnomalyResult(
                    anomaly_type="FREQUENCY_SPIKE",
                    severity="medium",
                    message="More than 5 transactions for this merchant today.",
                )
            )
        if metrics.recent_desc_count <= 1:
            anomalies.append(
                AnomalyResult(
                    anomaly_type="NEW_MERCHANT",
                    severity="low",
                    message="Merchant has no recent history in last 90 days.",
                )
            )

    if txn.txn_date.weekday() >= 5 and avg_amount and txn.amount > avg_amount * Decimal("5"):
        anomalies.append(
            AnomalyResult(
                anomaly_type="WEEKEND_LARGE",
                severity="medium",
                message="Large weekend transaction compared to recent average.",
            )
        )

    anomalies.extend(_recurring_anomalies(txn, metrics.prior_outflows))

    return anomalies[offset : offset + limit] if limit is not None else anomalies


def _recurring_anomalies(txn: AtomicTransactionView, outflows: Sequence[AtomicOutflow]) -> list[AnomalyResult]:
    """Flag a dearer or a further charge of a payee that is paid monthly."""
    key = payee_key(txn.description)
    if _direction_key(txn.direction) != TransactionDirection.OUT.value or not key:
        return []
    departure = recurring_departure(
        Charge(txn.id, txn.txn_date, txn.amount),
        (Charge(other.id, other.txn_date, other.amount) for other in outflows if payee_key(other.description) == key),
    )
    if departure is None:
        return []
    anomalies = []
    if departure.usual_amount is not None:
        anomalies.append(
            AnomalyResult(
                anomaly_type="RECURRING_PRICE_INCREASE",
                severity="medium",
                message=(
                    f"Recurring charge is higher than before: {txn.amount:.2f} {txn.currency}, "
                    f"at most {departure.usual_amount:.2f} {txn.currency} in the last three months."
                ),
            )
        )
    if departure.same_month_date is not None:
        anomalies.append(
            AnomalyResult(
                anomaly_type="RECURRING_SECOND_CHARGE",
                severity="medium",
                message=(
                    "Second charge in one month for a recurring charge; "
                    f"the other was on {departure.same_month_date.isoformat()}."
                ),
            )
        )
    return anomalies
