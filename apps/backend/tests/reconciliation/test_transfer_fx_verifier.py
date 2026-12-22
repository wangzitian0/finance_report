"""Pure V2 unit tests for transfer, FX, and multi-account split conservation."""

from decimal import Decimal

import pytest

from src.reconciliation import (
    verify_fx_transfer_conservation,
    verify_same_currency_transfer,
    verify_split_conservation,
)

pytestmark = pytest.mark.no_db


def test_verify_same_currency_transfer_conserves_exact_amount():
    verdict = verify_same_currency_transfer(Decimal("1500.00"), Decimal("1500.00"))
    assert verdict.conserved is True
    assert verdict.discrepancy == Decimal("0.00")
    assert verdict.realized_fx_gain_loss == Decimal("0.00")


def test_verify_same_currency_transfer_flags_mismatch():
    verdict = verify_same_currency_transfer(Decimal("1500.00"), Decimal("1499.00"))
    assert verdict.conserved is False
    assert verdict.discrepancy == Decimal("1.00")
    assert verdict.reason_code == "same_currency_transfer_mismatch"


@pytest.mark.uc("UC-30")
def test_verify_fx_transfer_conservation_computes_realized_fx_gain_loss():
    verdict = verify_fx_transfer_conservation(
        out_amount=Decimal("1000.00"),
        out_currency="USD",
        in_amount=Decimal("1350.00"),
        in_currency="SGD",
        base_currency="SGD",
        out_fx_rate=Decimal("1.34"),
        in_fx_rate=Decimal("1.00"),
        reference_rate=Decimal("1.34"),
        rate_tolerance=Decimal("0.02"),
    )
    assert verdict.conserved is True
    assert verdict.realized_fx_gain_loss == Decimal("10.00")
    assert verdict.discrepancy == Decimal("0.00")
    assert verdict.implied_rate is not None


def test_verify_fx_transfer_conservation_blocks_outlier_rate():
    verdict = verify_fx_transfer_conservation(
        out_amount=Decimal("1000.00"),
        out_currency="USD",
        in_amount=Decimal("1500.00"),
        in_currency="SGD",
        base_currency="SGD",
        out_fx_rate=Decimal("1.34"),
        in_fx_rate=Decimal("1.00"),
        reference_rate=Decimal("1.34"),
        rate_tolerance=Decimal("0.02"),
    )
    assert verdict.conserved is False
    assert verdict.reason_code == "fx_implied_rate_out_of_tolerance"


@pytest.mark.uc("UC-24", "UC-25")
def test_verify_split_conservation_payroll_and_mortgage():
    # Net bank inflow 4000 = Gross 5000 CREDIT - Tax 400 DEBIT - Pension 600 DEBIT
    payroll = verify_split_conservation(
        bank_amount=Decimal("4000.00"),
        bank_direction="IN",
        split_legs=[
            ("income_salary", Decimal("5000.00"), "CREDIT"),
            ("tax_withholding", Decimal("400.00"), "DEBIT"),
            ("cpf_deduction", Decimal("600.00"), "DEBIT"),
        ],
    )
    assert payroll.conserved is True
    assert payroll.discrepancy == Decimal("0.00")

    # Mortgage outflow 2200 = Principal 1500 DEBIT + Interest 700 DEBIT
    mortgage = verify_split_conservation(
        bank_amount=Decimal("2200.00"),
        bank_direction="OUT",
        split_legs=[
            ("mortgage_principal", Decimal("1500.00"), "DEBIT"),
            ("mortgage_interest", Decimal("700.00"), "DEBIT"),
        ],
    )
    assert mortgage.conserved is True
    assert mortgage.discrepancy == Decimal("0.00")

    bad_split = verify_split_conservation(
        bank_amount=Decimal("2200.00"),
        bank_direction="OUT",
        split_legs=[("mortgage_principal", Decimal("1500.00"), "DEBIT")],
    )
    assert bad_split.conserved is False
    assert bad_split.discrepancy == Decimal("700.00")
    assert bad_split.reason_code == "split_leg_imbalance"


def test_verify_transfer_rejects_float_inputs():
    with pytest.raises(TypeError):
        verify_same_currency_transfer(100.0, Decimal("100.00"))  # type: ignore[arg-type]
