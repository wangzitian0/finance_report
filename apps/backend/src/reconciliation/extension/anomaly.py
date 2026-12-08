"""Anomaly detection for reconciliation."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import AtomicTransactionView, get_atomic_transaction_anomaly_metrics
from src.reconciliation.extension.scoring import extract_merchant_tokens


@dataclass
class AnomalyResult:
    """Detected anomaly summary."""

    anomaly_type: str
    severity: str
    message: str


async def detect_anomalies(
    db: AsyncSession,
    txn: AtomicTransactionView,
    *,
    user_id: UUID,
    limit: int | None = None,
    offset: int = 0,
) -> list[AnomalyResult]:
    """Detect anomalies for a transaction."""
    anomalies: list[AnomalyResult] = []
    merchant_tokens = extract_merchant_tokens(txn.description)
    pattern: str | None = None
    if merchant_tokens:
        token = merchant_tokens[0]
        safe_token = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{safe_token}%"

    metrics = await get_atomic_transaction_anomaly_metrics(
        db,
        user_id,
        txn_id=getattr(txn, "id", None),
        txn_date=txn.txn_date,
        currency=txn.currency,
        direction=txn.direction,
        description_pattern=pattern,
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

    return anomalies[offset : offset + limit] if limit is not None else anomalies
