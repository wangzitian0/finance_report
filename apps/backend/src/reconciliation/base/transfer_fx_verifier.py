"""Pure V2 strong-code conservation verifiers for transfers, FX conversions, and splits."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal

PENNY = Decimal("0.01")
ZERO = Decimal("0.00")


def _require_decimal(value: Decimal, field_name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be Decimal, got {type(value).__name__}")
    return value


def _q2(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True, slots=True)
class TransferFxVerdict:
    """Falsifiable conservation verdict for a transfer, FX conversion, or split posting."""

    conserved: bool
    kind: Literal["same_currency_transfer", "fx_transfer", "split_disposition"]
    source_amount: Decimal
    target_amount: Decimal
    realized_fx_gain_loss: Decimal = ZERO
    implied_rate: Decimal | None = None
    discrepancy: Decimal = ZERO
    reason_code: str | None = None


def verify_same_currency_transfer(out_amount: Decimal, in_amount: Decimal) -> TransferFxVerdict:
    """Verify 1:1 principal conservation between same-currency outflow and inflow legs."""
    out_dec = _q2(_require_decimal(out_amount, "out_amount"))
    in_dec = _q2(_require_decimal(in_amount, "in_amount"))
    if out_dec <= ZERO or in_dec <= ZERO:
        return TransferFxVerdict(
            conserved=False,
            kind="same_currency_transfer",
            source_amount=out_dec,
            target_amount=in_dec,
            discrepancy=_q2(abs(in_dec - out_dec)),
            reason_code="transfer_amount_must_be_positive",
        )
    discrepancy = _q2(abs(in_dec - out_dec))
    conserved = discrepancy == ZERO
    return TransferFxVerdict(
        conserved=conserved,
        kind="same_currency_transfer",
        source_amount=out_dec,
        target_amount=in_dec,
        realized_fx_gain_loss=ZERO,
        implied_rate=Decimal("1"),
        discrepancy=discrepancy,
        reason_code=None if conserved else "same_currency_transfer_mismatch",
    )


def verify_fx_transfer_conservation(
    *,
    out_amount: Decimal,
    out_currency: str,
    in_amount: Decimal,
    in_currency: str,
    base_currency: str,
    out_fx_rate: Decimal,
    in_fx_rate: Decimal,
    reference_rate: Decimal | None = None,
    rate_tolerance: Decimal = Decimal("0.02"),
) -> TransferFxVerdict:
    """Verify base-currency conservation for cross-currency transfers with realized FX gain/loss."""
    out_dec = _q2(_require_decimal(out_amount, "out_amount"))
    in_dec = _q2(_require_decimal(in_amount, "in_amount"))
    out_rate_dec = _require_decimal(out_fx_rate, "out_fx_rate")
    in_rate_dec = _require_decimal(in_fx_rate, "in_fx_rate")
    tol_dec = _require_decimal(rate_tolerance, "rate_tolerance")
    if reference_rate is not None:
        reference_rate = _require_decimal(reference_rate, "reference_rate")

    _ = out_currency.strip().upper(), in_currency.strip().upper(), base_currency.strip().upper()
    if out_dec <= ZERO or in_dec <= ZERO or out_rate_dec <= Decimal("0") or in_rate_dec <= Decimal("0"):
        return TransferFxVerdict(
            conserved=False,
            kind="fx_transfer",
            source_amount=out_dec,
            target_amount=in_dec,
            discrepancy=ZERO,
            reason_code="fx_transfer_inputs_must_be_positive",
        )

    implied = in_dec / out_dec
    if reference_rate is not None:
        if reference_rate <= Decimal("0"):
            return TransferFxVerdict(
                conserved=False,
                kind="fx_transfer",
                source_amount=out_dec,
                target_amount=in_dec,
                implied_rate=implied,
                reason_code="fx_reference_rate_must_be_positive",
            )
        deviation = abs(implied - reference_rate) / reference_rate
        if deviation > tol_dec:
            return TransferFxVerdict(
                conserved=False,
                kind="fx_transfer",
                source_amount=out_dec,
                target_amount=in_dec,
                implied_rate=implied,
                discrepancy=_q2(abs(_q2(in_dec * in_rate_dec) - _q2(out_dec * out_rate_dec))),
                reason_code="fx_implied_rate_out_of_tolerance",
            )

    source_base = _q2(out_dec * out_rate_dec)
    target_base = _q2(in_dec * in_rate_dec)
    realized = _q2(target_base - source_base)
    return TransferFxVerdict(
        conserved=True,
        kind="fx_transfer",
        source_amount=source_base,
        target_amount=target_base,
        realized_fx_gain_loss=realized,
        implied_rate=implied,
        discrepancy=ZERO,
        reason_code=None,
    )


def verify_split_conservation(
    *,
    bank_amount: Decimal,
    bank_direction: Literal["IN", "OUT"],
    split_legs: Sequence[tuple[str, Decimal, Literal["DEBIT", "CREDIT"]]],
) -> TransferFxVerdict:
    """Verify multi-account split double-entry conservation against the bank leg."""
    bank_dec = _q2(_require_decimal(bank_amount, "bank_amount"))
    if bank_dec <= ZERO or bank_direction not in ("IN", "OUT") or not split_legs:
        return TransferFxVerdict(
            conserved=False,
            kind="split_disposition",
            source_amount=bank_dec,
            target_amount=ZERO,
            discrepancy=bank_dec,
            reason_code="invalid_split_inputs",
        )

    debit_total = bank_dec if bank_direction == "IN" else ZERO
    credit_total = bank_dec if bank_direction == "OUT" else ZERO

    for role, leg_amount, leg_direction in split_legs:
        amt = _q2(_require_decimal(leg_amount, f"split_leg[{role}].amount"))
        if amt <= ZERO or leg_direction not in ("DEBIT", "CREDIT"):
            return TransferFxVerdict(
                conserved=False,
                kind="split_disposition",
                source_amount=bank_dec,
                target_amount=ZERO,
                discrepancy=bank_dec,
                reason_code="invalid_split_leg",
            )
        if leg_direction == "DEBIT":
            debit_total = _q2(debit_total + amt)
        else:
            credit_total = _q2(credit_total + amt)

    discrepancy = _q2(abs(debit_total - credit_total))
    conserved = discrepancy == ZERO
    return TransferFxVerdict(
        conserved=conserved,
        kind="split_disposition",
        source_amount=debit_total,
        target_amount=credit_total,
        discrepancy=discrepancy,
        reason_code=None if conserved else "split_leg_imbalance",
    )
