"""Penny-rounding adjustment lines between a bank balance and a book balance.

``calculate_reconciliation_adjustment`` serves the reconciliation router (Flow 18). All
arithmetic is Decimal, quantized to 2 dp. The adjustment lines balance exactly: debits
equal credits.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.audit.money import Currency, to_money
from src.ledger.base.vocabulary import (
    REALIZED_FX_GAIN_CODE,
    REALIZED_FX_LOSS_CODE,
    AccountType,
    Direction,
)

__all__ = [
    "CurrencySplitLine",
    "FxTransferSplitPlan",
    "SplitLine",
    "ReconciliationAdjustment",
    "calculate_fx_transfer_split",
    "calculate_reconciliation_adjustment",
]

ZERO = Decimal("0")
FX_SCALE = Decimal("0.000001")


def quantize_money(v: Decimal) -> Decimal:
    """Quantize to standard two decimal places using canonical banker's rounding."""
    return to_money(v)


class SplitLine(BaseModel):
    """One double-entry line in a composite split."""

    model_config = ConfigDict(frozen=True)

    role: str
    account_kind: AccountType
    direction: Direction
    amount: Decimal = Field(gt=ZERO)
    account_code: str | None = None

    @property
    def account_type(self) -> AccountType:
        return self.account_kind

    @field_validator("amount")
    @classmethod
    def _quantized(cls, v: Decimal) -> Decimal:
        return quantize_money(v)


def _assert_balanced(lines: Sequence[SplitLine]) -> None:
    if not lines:
        return
    if len(lines) < 2:
        raise ValueError(f"split must have at least 2 lines, got {len(lines)}")
    debits = ZERO
    credits = ZERO
    for item in lines:
        if item.amount <= ZERO:
            raise ValueError(f"split line amount must be > 0, got {item.amount}")
        if item.direction == Direction.DEBIT:
            debits += item.amount
        else:
            credits += item.amount
    if debits != credits:
        raise ValueError(f"split unbalanced: debit {debits} != credit {credits}")


class ReconciliationAdjustment(BaseModel):
    """Result of immaterial rounding / penny discrepancy write-off."""

    model_config = ConfigDict(frozen=True)

    bank_balance: Decimal
    book_balance: Decimal
    difference: Decimal
    is_gain: bool
    lines: tuple[SplitLine, ...]

    @model_validator(mode="after")
    def _invariants(self) -> ReconciliationAdjustment:
        _assert_balanced(self.lines)
        return self


def calculate_reconciliation_adjustment(
    bank_balance: Decimal,
    book_balance: Decimal,
    threshold: Decimal = Decimal("0.05"),
) -> ReconciliationAdjustment:
    """Calculate small penny rounding adjustment between bank and book balance."""
    bank = quantize_money(bank_balance)
    book = quantize_money(book_balance)
    diff = quantize_money(bank - book)

    if abs(diff) > quantize_money(threshold):
        raise ValueError(f"difference {diff} exceeds immaterial threshold {threshold}")

    is_gain = diff > ZERO
    abs_diff = abs(diff)

    if diff == ZERO:
        lines: tuple[SplitLine, ...] = ()
    elif is_gain:
        lines = (
            SplitLine(
                role="bank_adjustment",
                account_kind=AccountType.ASSET,
                direction=Direction.DEBIT,
                amount=abs_diff,
            ),
            SplitLine(
                role="rounding_income",
                account_kind=AccountType.INCOME,
                direction=Direction.CREDIT,
                amount=abs_diff,
            ),
        )
    else:
        lines = (
            SplitLine(
                role="rounding_expense",
                account_kind=AccountType.EXPENSE,
                direction=Direction.DEBIT,
                amount=abs_diff,
            ),
            SplitLine(
                role="bank_adjustment",
                account_kind=AccountType.ASSET,
                direction=Direction.CREDIT,
                amount=abs_diff,
            ),
        )

    return ReconciliationAdjustment(
        bank_balance=bank,
        book_balance=book,
        difference=diff,
        is_gain=is_gain,
        lines=lines,
    )


def _line_base_amount(line: CurrencySplitLine, *, base_currency: str) -> Decimal:
    if line.currency == base_currency:
        return quantize_money(line.amount)
    if line.fx_rate is None or line.fx_rate <= ZERO:
        raise ValueError(f"Foreign currency line {line.currency} requires positive fx_rate")
    return quantize_money(line.amount * line.fx_rate)


class CurrencySplitLine(BaseModel):
    """One balanced ledger split line carrying currency and optional FX rate."""

    model_config = ConfigDict(frozen=True)

    role: str
    account_kind: AccountType
    direction: Direction
    amount: Decimal = Field(gt=ZERO)
    currency: str
    fx_rate: Decimal | None = None
    account_code: str | None = None

    @field_validator("amount")
    @classmethod
    def _quantize_amt(cls, v: Decimal) -> Decimal:
        return quantize_money(v)

    @field_validator("currency")
    @classmethod
    def _normalize_ccy(cls, v: str) -> str:
        return Currency.of(v).code

    @field_validator("fx_rate")
    @classmethod
    def _quantize_fx(cls, v: Decimal | None) -> Decimal | None:
        if v is None:
            return None
        if v <= ZERO:
            raise ValueError(f"fx_rate must be positive, got {v}")
        return v.quantize(FX_SCALE)


def _assert_base_balanced(lines: Sequence[CurrencySplitLine], *, base_currency: str) -> None:
    if len(lines) < 2:
        raise ValueError(f"split must have at least 2 lines, got {len(lines)}")
    debits = ZERO
    credits = ZERO
    for line in lines:
        base_amt = _line_base_amount(line, base_currency=base_currency)
        if line.direction == Direction.DEBIT:
            debits += base_amt
        else:
            credits += base_amt
    if abs(debits - credits) > Decimal("0.01"):
        raise ValueError(f"multi-currency split unbalanced in {base_currency}: debit {debits} != credit {credits}")


class FxTransferSplitPlan(BaseModel):
    """Pure balanced two-leg Processing (1199) + Realized FX Gain/Loss plan."""

    model_config = ConfigDict(frozen=True)

    base_currency: str
    source_base_amount: Decimal
    dest_base_amount: Decimal
    fx_gain_loss: Decimal
    out_leg_lines: tuple[CurrencySplitLine, ...]
    in_leg_lines: tuple[CurrencySplitLine, ...]

    @model_validator(mode="after")
    def _validate_equilibrium(self) -> FxTransferSplitPlan:
        _assert_base_balanced(self.out_leg_lines, base_currency=self.base_currency)
        _assert_base_balanced(self.in_leg_lines, base_currency=self.base_currency)
        out_clearing = sum(
            (ln.amount for ln in self.out_leg_lines if ln.account_code == "1199" and ln.direction == Direction.DEBIT),
            ZERO,
        )
        in_clearing = sum(
            (ln.amount for ln in self.in_leg_lines if ln.account_code == "1199" and ln.direction == Direction.CREDIT),
            ZERO,
        )
        if out_clearing != in_clearing:
            raise ValueError(f"1199 Processing clearing mismatch: {out_clearing} != {in_clearing}")
        return self


def calculate_fx_transfer_split(
    *,
    source_amount: Decimal,
    source_currency: str,
    dest_amount: Decimal,
    dest_currency: str,
    base_currency: str,
    source_fx_rate: Decimal | None = None,
    dest_fx_rate: Decimal | None = None,
) -> FxTransferSplitPlan:
    """Compute balanced 1199 Processing out/in leg lines plus Realized FX Gain/Loss (4210/5310)."""
    norm_base = Currency.of(base_currency).code
    norm_src_ccy = Currency.of(source_currency).code
    norm_dst_ccy = Currency.of(dest_currency).code
    amt_src = quantize_money(source_amount)
    amt_dst = quantize_money(dest_amount)
    if amt_src <= ZERO or amt_dst <= ZERO:
        raise ValueError("FX transfer source and destination amounts must be positive")

    src_rate = None if norm_src_ccy == norm_base else source_fx_rate
    if norm_src_ccy != norm_base and (src_rate is None or src_rate <= ZERO):
        raise ValueError(f"source_fx_rate is required for {norm_src_ccy} -> {norm_base}")
    dst_rate = None if norm_dst_ccy == norm_base else dest_fx_rate
    if norm_dst_ccy != norm_base and (dst_rate is None or dst_rate <= ZERO):
        raise ValueError(f"dest_fx_rate is required for {norm_dst_ccy} -> {norm_base}")

    src_base = amt_src if norm_src_ccy == norm_base else quantize_money(amt_src * src_rate)  # type: ignore[operator]
    dst_base = amt_dst if norm_dst_ccy == norm_base else quantize_money(amt_dst * dst_rate)  # type: ignore[operator]
    fx_diff = quantize_money(dst_base - src_base)

    out_lines = (
        CurrencySplitLine(
            role="processing_clearing",
            account_kind=AccountType.ASSET,
            direction=Direction.DEBIT,
            amount=src_base,
            currency=norm_base,
            account_code="1199",
        ),
        CurrencySplitLine(
            role="source_account",
            account_kind=AccountType.ASSET,
            direction=Direction.CREDIT,
            amount=amt_src,
            currency=norm_src_ccy,
            fx_rate=src_rate,
        ),
    )

    in_lines_list: list[CurrencySplitLine] = [
        CurrencySplitLine(
            role="dest_account",
            account_kind=AccountType.ASSET,
            direction=Direction.DEBIT,
            amount=amt_dst,
            currency=norm_dst_ccy,
            fx_rate=dst_rate,
        ),
        CurrencySplitLine(
            role="processing_clearing",
            account_kind=AccountType.ASSET,
            direction=Direction.CREDIT,
            amount=src_base,
            currency=norm_base,
            account_code="1199",
        ),
    ]
    if fx_diff > ZERO:
        in_lines_list.append(
            CurrencySplitLine(
                role="realized_fx_gain",
                account_kind=AccountType.INCOME,
                direction=Direction.CREDIT,
                amount=fx_diff,
                currency=norm_base,
                account_code=REALIZED_FX_GAIN_CODE,
            )
        )
    elif fx_diff < ZERO:
        in_lines_list.append(
            CurrencySplitLine(
                role="realized_fx_loss",
                account_kind=AccountType.EXPENSE,
                direction=Direction.DEBIT,
                amount=abs(fx_diff),
                currency=norm_base,
                account_code=REALIZED_FX_LOSS_CODE,
            )
        )

    return FxTransferSplitPlan(
        base_currency=norm_base,
        source_base_amount=src_base,
        dest_base_amount=dst_base,
        fx_gain_loss=fx_diff,
        out_leg_lines=out_lines,
        in_leg_lines=tuple(in_lines_list),
    )
