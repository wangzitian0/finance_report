"""Pure Processing virtual-account core (`code="1199"`) and transfer-pair scoring."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Generic, TypeVar
from uuid import UUID

from src.ledger.base.validators import ValidationError
from src.ledger.base.vocabulary import AccountType, Direction

PROCESSING_ACCOUNT_CODE = "1199"
PROCESSING_ACCOUNT_NAME = "Processing"
PROCESSING_ACCOUNT_TYPE = AccountType.ASSET
PROCESSING_ACCOUNT_DESCRIPTION = "System-managed virtual account for tracking in-transit transfers"

AUTO_PAIR_THRESHOLD = 85
AMOUNT_WEIGHT = Decimal("0.30")
DESCRIPTION_WEIGHT = Decimal("0.50")
DATE_WEIGHT = Decimal("0.20")
MAX_DATE_DIFF_DAYS = 2
FX_BASE_SPREAD_TOLERANCE = Decimal("0.03")


class ProcessingCurrencyConflictError(ValidationError):
    """Persisted Processing account conflicts with the effective base currency."""


class TransferAccountCurrencyMismatchError(ValidationError):
    """Transfer leg cannot use the non-FX Processing posting path."""


@dataclass(frozen=True)
class ProcessingAccount:
    """Fixed identity of the per-user Processing virtual account."""

    code: str = PROCESSING_ACCOUNT_CODE
    name: str = PROCESSING_ACCOUNT_NAME
    type: AccountType = PROCESSING_ACCOUNT_TYPE
    description: str = PROCESSING_ACCOUNT_DESCRIPTION
    is_system: bool = True


EntryT = TypeVar("EntryT")


@dataclass
class TransferPair(Generic[EntryT]):  # noqa: UP046
    """Matched pair of transfer entries."""

    out_entry: EntryT
    in_entry: EntryT
    confidence: int
    score_breakdown: dict[str, float]


def _validate_transfer_params(amount: Decimal, description: str) -> None:
    if amount <= Decimal("0"):
        raise ValueError("Transfer amount must be positive")
    if not description or not description.strip():
        raise ValueError("Transfer description must not be empty")


def _score_amount_match(amount1: Decimal, amount2: Decimal) -> float:
    diff = abs(amount1 - amount2)
    for limit, score in (
        (Decimal("0.01"), 100.0),
        (Decimal("0.10"), 95.0),
        (Decimal("1.00"), 85.0),
        (Decimal("5.00"), 70.0),
    ):
        if diff <= limit:
            return score
    if amount1 == Decimal("0"):
        return 0.0
    return float(round(max(Decimal("0"), Decimal("100") - (diff / amount1) * Decimal("100")), 2))


def _score_date_proximity(date1: date, date2: date) -> float:
    diff_days = abs((date1 - date2).days)
    for limit, score in ((0, 100.0), (1, 95.0), (3, 85.0), (7, 70.0)):
        if diff_days <= limit:
            return score
    return float(max(0, 100 - diff_days * 10))


def _calculate_pair_confidence(
    out_entry: Any,
    in_entry: Any,
    processing_account_id: UUID | None = None,
    *,
    description_scorer: Callable[[str | None, str | None], float],
) -> tuple[int, dict[str, float]]:
    if processing_account_id is None:
        processing_account_id = next(
            (line.account_id for line in out_entry.lines if line.direction == Direction.DEBIT), None
        )
    out_amount = next(
        (
            line.amount
            for line in out_entry.lines
            if line.account_id == processing_account_id and line.direction == Direction.DEBIT
        ),
        Decimal("0"),
    )
    in_amount = next(
        (
            line.amount
            for line in in_entry.lines
            if line.account_id == processing_account_id and line.direction == Direction.CREDIT
        ),
        Decimal("0"),
    )
    diff_days = abs((out_entry.entry_date - in_entry.entry_date).days)
    out_native = next((line for line in out_entry.lines if line.account_id != processing_account_id), None)
    in_native = next((line for line in in_entry.lines if line.account_id != processing_account_id), None)
    out_ccy = str(getattr(out_native, "currency", "") or "").upper()
    in_ccy = str(getattr(in_native, "currency", "") or "").upper()
    is_cross_currency = bool(out_ccy and in_ccy and out_ccy != in_ccy)
    amount_score = _score_amount_match(out_amount, in_amount)
    desc_score = description_scorer(out_entry.memo, in_entry.memo)
    date_score = _score_date_proximity(out_entry.entry_date, in_entry.entry_date)
    breakdown = {
        "amount": amount_score,
        "description": desc_score,
        "date": date_score,
    }
    max_amt = max(out_amount, in_amount)
    rel_spread = abs(out_amount - in_amount) / max_amt if max_amt > Decimal("0") else Decimal("1")
    # Legs pair by themselves only when the money agrees. Settlement books whatever is left as exchange gain or loss,
    # so one currency needs the same amount and two currencies a base-equivalent spread within tolerance.
    if is_cross_currency:
        amounts_agree = rel_spread <= FX_BASE_SPREAD_TOLERANCE
    elif out_ccy and in_ccy:
        amounts_agree = out_native.amount == in_native.amount
    else:
        amounts_agree = abs(out_amount - in_amount) <= Decimal("0.01")

    if diff_days > MAX_DATE_DIFF_DAYS or not amounts_agree:
        weighted = sum(
            (
                Decimal(str(breakdown[k])) * w
                for k, w in (
                    ("amount", AMOUNT_WEIGHT),
                    ("description", DESCRIPTION_WEIGHT),
                    ("date", DATE_WEIGHT),
                )
            ),
            Decimal("0"),
        )
        return min(AUTO_PAIR_THRESHOLD - 1, int(round(weighted, 0))), breakdown

    positive_legs = out_amount > Decimal("0") and in_amount > Decimal("0")
    if positive_legs and abs(out_amount - in_amount) <= Decimal("0.01"):
        # Exact base-equivalent or same-currency match within +-2 days pairs name-agnostically; description ties rank.
        score = min(100, 90 + (2 - diff_days) * 2 + int(round(Decimal(str(desc_score)) * Decimal("0.06"))))
        return score, breakdown
    if is_cross_currency and positive_legs and rel_spread <= FX_BASE_SPREAD_TOLERANCE:
        # Cross-currency legs within +-2 days and <=3% base spread pair name-agnostically (#2966).
        base_score = Decimal("96") - rel_spread * Decimal("300") - Decimal(diff_days)
        tie_bonus = Decimal(str(desc_score)) * Decimal("0.02")
        score = max(AUTO_PAIR_THRESHOLD + 1, min(100, int(round(base_score + tie_bonus))))
        return score, breakdown

    total = sum(
        (
            Decimal(str(breakdown[k])) * w
            for k, w in (
                ("amount", AMOUNT_WEIGHT),
                ("description", DESCRIPTION_WEIGHT),
                ("date", DATE_WEIGHT),
            )
        ),
        Decimal("0"),
    )
    return int(round(total, 0)), breakdown
