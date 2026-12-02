"""Pure V5 3-statement hard articulation verifier (`A = L + E`, net income, cash rollforward, FX)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True, slots=True)
class ArticulationCheckFailure:
    """Single falsifiable articulation or missing-FX check failure."""

    code: str
    message: str
    severity: Literal["error", "warning"] = "error"
    delta: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ArticulationVerdict:
    """Structured verdict across balance sheet, income statement, and cash flow."""

    is_balanced: bool
    equation_delta: Decimal
    net_income_aligned: bool
    cash_rollforward_aligned: bool
    missing_fx_pairs: tuple[str, ...]
    failures: tuple[ArticulationCheckFailure, ...]

    @property
    def is_articulated(self) -> bool:
        """Return True when all hard three-statement articulation checks pass."""
        return not any(failure.severity == "error" for failure in self.failures)


def verify_three_statement_articulation(
    *,
    balance_sheet_is_balanced: bool,
    balance_sheet_equation_delta: Decimal,
    balance_sheet_net_income: Decimal,
    cumulative_ledger_net_income: Decimal,
    income_statement_net_income: Decimal,
    period_ledger_net_income: Decimal,
    income_statement_line_count: int,
    cash_flow_beginning_cash: Decimal,
    cash_flow_ending_cash: Decimal,
    cash_flow_net_cash_flow: Decimal,
    cash_flow_opening_adjustment: Decimal = Decimal("0"),
    missing_fx_pairs: Sequence[str] = (),
    balance_tolerance: Decimal = Decimal("0.01"),
    income_line_rounding_tolerance: Decimal = Decimal("0.005"),
) -> ArticulationVerdict:
    """Verify hard mathematical articulation across the three financial statements."""
    failures: list[ArticulationCheckFailure] = []

    is_balanced = balance_sheet_is_balanced and abs(balance_sheet_equation_delta) < balance_tolerance
    if not is_balanced:
        failures.append(
            ArticulationCheckFailure(
                code="balance_sheet_equation_failed",
                message="The balance sheet does not balance.",
                severity="error",
                delta=balance_sheet_equation_delta,
            )
        )

    cumulative_delta = balance_sheet_net_income - cumulative_ledger_net_income
    period_delta = income_statement_net_income - period_ledger_net_income
    period_tolerance = income_line_rounding_tolerance * max(1, income_statement_line_count)
    net_income_aligned = cumulative_delta == Decimal("0") and abs(period_delta) <= period_tolerance
    if not net_income_aligned:
        failures.append(
            ArticulationCheckFailure(
                code="statement_net_income_mismatch",
                message="Statement net income differs from the ledger for its cumulative or selected period.",
                severity="error",
                delta=cumulative_delta if cumulative_delta != Decimal("0") else period_delta,
            )
        )

    cash_rollforward = cash_flow_ending_cash - cash_flow_beginning_cash
    expected_cash_change = cash_flow_net_cash_flow + cash_flow_opening_adjustment
    cash_delta = cash_rollforward - expected_cash_change
    cash_rollforward_aligned = cash_delta == Decimal("0")
    if not cash_rollforward_aligned:
        failures.append(
            ArticulationCheckFailure(
                code="cash_flow_rollforward_failed",
                message="Beginning cash plus net cash flow and opening balance adjustment does not equal ending cash.",
                severity="error",
                delta=cash_delta,
            )
        )

    normalized_fx = tuple(sorted({pair.strip() for pair in missing_fx_pairs if pair and pair.strip()}))
    if normalized_fx:
        failures.append(
            ArticulationCheckFailure(
                code="missing_fx_rates",
                message=f"Missing FX rates block complete restatement: {', '.join(normalized_fx)}.",
                severity="error",
                delta=None,
            )
        )

    return ArticulationVerdict(
        is_balanced=is_balanced,
        equation_delta=balance_sheet_equation_delta,
        net_income_aligned=net_income_aligned,
        cash_rollforward_aligned=cash_rollforward_aligned,
        missing_fx_pairs=normalized_fx,
        failures=tuple(failures),
    )


__all__ = [
    "ArticulationCheckFailure",
    "ArticulationVerdict",
    "verify_three_statement_articulation",
]
