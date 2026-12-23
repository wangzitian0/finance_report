"""Unit tests for the pure V5 3-statement articulation verifier."""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.reporting import (
    ArticulationCheckFailure,
    ArticulationVerdict,
    verify_three_statement_articulation,
)

pytestmark = pytest.mark.no_db


def _clean_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "balance_sheet_is_balanced": True,
        "balance_sheet_equation_delta": Decimal("0.00"),
        "balance_sheet_net_income": Decimal("1200.00"),
        "cumulative_ledger_net_income": Decimal("1200.00"),
        "income_statement_net_income": Decimal("400.00"),
        "period_ledger_net_income": Decimal("400.00"),
        "income_statement_line_count": 3,
        "cash_flow_beginning_cash": Decimal("500.00"),
        "cash_flow_ending_cash": Decimal("900.00"),
        "cash_flow_net_cash_flow": Decimal("400.00"),
        "cash_flow_opening_adjustment": Decimal("0.00"),
        "missing_fx_pairs": (),
    }
    base.update(overrides)
    return base


def test_articulation_verifier_passes_when_all_statements_align() -> None:
    verdict = verify_three_statement_articulation(**_clean_kwargs())  # type: ignore[arg-type]
    assert isinstance(verdict, ArticulationVerdict)
    assert verdict.is_articulated is True
    assert verdict.is_balanced is True
    assert verdict.net_income_aligned is True
    assert verdict.cash_rollforward_aligned is True
    assert verdict.missing_fx_pairs == ()
    assert verdict.failures == ()


def test_articulation_verifier_flags_equation_net_income_cash_and_missing_fx() -> None:
    verdict = verify_three_statement_articulation(
        **_clean_kwargs(
            balance_sheet_is_balanced=False,
            balance_sheet_equation_delta=Decimal("12.34"),
            balance_sheet_net_income=Decimal("1000.00"),
            cumulative_ledger_net_income=Decimal("950.00"),
            cash_flow_ending_cash=Decimal("910.00"),
            missing_fx_pairs=("EUR/SGD", "USD/SGD", "EUR/SGD"),
        )  # type: ignore[arg-type]
    )
    assert verdict.is_articulated is False
    assert verdict.is_balanced is False
    assert verdict.net_income_aligned is False
    assert verdict.cash_rollforward_aligned is False
    assert verdict.missing_fx_pairs == ("EUR/SGD", "USD/SGD")
    codes = [f.code for f in verdict.failures]
    assert codes == [
        "balance_sheet_equation_failed",
        "statement_net_income_mismatch",
        "cash_flow_rollforward_failed",
        "missing_fx_rates",
    ]
    assert all(isinstance(f, ArticulationCheckFailure) for f in verdict.failures)


def test_articulation_verifier_respects_line_rounding_tolerance() -> None:
    verdict = verify_three_statement_articulation(
        **_clean_kwargs(
            income_statement_net_income=Decimal("400.01"),
            period_ledger_net_income=Decimal("400.00"),
            income_statement_line_count=2,
        )  # type: ignore[arg-type]
    )
    assert verdict.net_income_aligned is True
    assert verdict.is_articulated is True


def test_articulation_verifier_catches_spoofed_bs_cf_bridge_bs_cash_and_net_worth_rollforward() -> None:
    spoofed = verify_three_statement_articulation(
        **_clean_kwargs(
            balance_sheet_is_balanced=True,
            balance_sheet_equation_delta=Decimal("0.00"),
            balance_sheet_total_assets=Decimal("1000.00"),
            balance_sheet_total_liabilities=Decimal("100.00"),
            balance_sheet_total_equity=Decimal("200.00"),
            balance_sheet_net_income=Decimal("1200.00"),
            cash_flow_bridge_reconciles=False,
            cash_flow_discrepancy=Decimal("2.50"),
            balance_sheet_cash_total=Decimal("895.00"),
            prior_balance_sheet_net_worth=Decimal("1000.00"),
            ending_balance_sheet_net_worth=Decimal("1420.00"),
            period_equity_and_valuation_delta=Decimal("0.00"),
        )  # type: ignore[arg-type]
    )
    assert spoofed.is_articulated is False
    assert spoofed.is_balanced is False
    assert spoofed.cash_rollforward_aligned is False
    assert {f.code for f in spoofed.failures} == {
        "balance_sheet_equation_failed",
        "cash_flow_bridge_failed",
        "cash_flow_balance_sheet_mismatch",
        "net_worth_rollforward_failed",
    }
