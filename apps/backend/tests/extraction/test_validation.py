from decimal import Decimal

import pytest

from src.audit.money.balances import CurrencyBalances
from src.extraction.base.validation import (
    _safe_parse_decimal,
    bank_currency_balances,
    compute_confidence_breakdown,
    evaluate_statement_balance,
    split_multi_account_extraction,
    validate_balance_per_currency,
    validate_completeness,
)

pytestmark = pytest.mark.no_db


def _eval_payload(d: dict) -> dict:
    return evaluate_statement_balance(
        opening=_safe_parse_decimal(d.get("opening_balance")),
        closing=_safe_parse_decimal(d.get("closing_balance")),
        currency=d.get("currency"),
        currency_balances=d.get("balances"),
        transactions=d.get("transactions") or [],
    )


@pytest.mark.parametrize(
    ("extracted", "expected_valid", "note_sub"),
    [
        (
            {
                "opening_balance": "100.00",
                "closing_balance": "200.00",
                "transactions": [{"amount": "10.00", "direction": "IN"}],
            },
            False,
            "Balance mismatch",
        ),
        (
            {
                "opening_balance": "100.00",
                "closing_balance": "100.05",
                "transactions": [{"amount": "0.05", "direction": "IN"}],
            },
            True,
            None,
        ),
        (
            {
                "opening_balance": "100.00",
                "closing_balance": "80.00",
                "transactions": [{"amount": "-20.00", "direction": "OUT"}],
            },
            True,
            None,
        ),
        (
            {
                "opening_balance": "100.00",
                "closing_balance": "80.00",
                "transactions": [{"amount": "20.00", "direction": "DEBIT"}],
            },
            True,
            None,
        ),
        ({"opening_balance": "100.00", "closing_balance": "100.00", "transactions": [{}]}, False, "Validation error"),
        (
            {"opening_balance": "100.00", "closing_balance": "110.00", "transactions": [{"direction": "IN"}]},
            False,
            "Validation error",
        ),
    ],
)
def test_validate_balance_cases(extracted, expected_valid, note_sub) -> None:
    result = _eval_payload(extracted)
    assert result["balance_valid"] is expected_valid
    if note_sub:
        assert note_sub in (result["notes"] or "")


def test_completeness_and_confidence_scoring() -> None:
    missing = validate_completeness({"institution": "DBS", "period_start": "2025-01-01"})
    assert {"period_end", "opening_balance", "closing_balance"}.issubset(missing)
    partial = {
        "institution": "DBS",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "100.00",
        "closing_balance": None,
        "transactions": [{"amount": "0.00", "direction": "IN"}],
    }
    assert (
        compute_confidence_breakdown(
            partial, {"balance_valid": True, "difference": "0.00"}, validate_completeness(partial)
        ).score
        < 100
    )
    many = {
        "institution": "DBS",
        "period_start": "2025-01-01",
        "period_end": "2025-01-31",
        "opening_balance": "100.00",
        "closing_balance": "100.00",
        "transactions": [{"amount": "1.00", "direction": "IN"} for _ in range(501)],
    }
    assert compute_confidence_breakdown(many, {"balance_valid": False, "difference": "5.00"}, []).score >= 0
    moomoo = {
        "institution": "Moomoo",
        "currency": "SGD",
        "period_start": "2026-05-01",
        "period_end": "2026-05-31",
        "opening_balance": "100.00",
        "closing_balance": "90.00",
        "transactions": [
            {"amount": "10.00", "direction": "IN", "currency": "SGD", "balance_after": "110.00"},
            {"amount": "20.00", "direction": "DEBIT", "currency": "SGD", "balance_after": "90.00"},
        ],
    }
    assert compute_confidence_breakdown(moomoo, {"balance_valid": True, "difference": "0.00"}, []).score >= 90
    no_proof = {
        **moomoo,
        "opening_balance": "0.00",
        "closing_balance": "400.00",
        "transactions": [
            {"amount": "500.00", "direction": "IN", "currency": "SGD", "balance_after": "500.00"},
            {"amount": "100.00", "direction": "OUT", "currency": "SGD", "balance_after": "400.00"},
        ],
    }
    assert (
        compute_confidence_breakdown(
            no_proof, {"balance_valid": True, "difference": "0.00", "balance_proof_available": False}, []
        ).score
        <= 59
    )
    bad = {
        "institution": "DBS",
        "period_start": "bad-date",
        "period_end": "bad-date",
        "opening_balance": "invalid",
        "closing_balance": "invalid",
        "transactions": [],
    }
    assert (
        compute_confidence_breakdown(
            bad, {"balance_valid": False, "difference": None}, validate_completeness(bad)
        ).score
        >= 0
    )
    small_diff = {**partial, "closing_balance": "101.00", "transactions": [{"amount": "1.00", "direction": "IN"}]}
    assert (
        compute_confidence_breakdown(
            small_diff, {"balance_valid": False, "difference": "0.50"}, validate_completeness(small_diff)
        ).score
        >= 30
    )


def test_split_multi_account_extraction_splits_unbalanced_multiccy_flat_payload() -> None:
    """Flat multi-currency payloads without complete printed balances split per currency without fabricating balances."""
    flat_payload = {
        "institution": "Silk Road Banking",
        "account_last4": "7323",
        "currency": "HKD",
        "period_start": "2025-09-01",
        "period_end": "2025-09-30",
        "opening_balance": None,
        "closing_balance": "18364.12",
        "balances": [{"currency": "HKD", "opening": None, "closing": "18364.12"}],
        "transactions": [
            {"date": "2025-09-01", "amount": "153.01", "direction": "OUT", "currency": "HKD"},
            {"date": "2025-09-20", "amount": "181.04", "direction": "OUT", "currency": "USD"},
        ],
    }
    slices = split_multi_account_extraction(flat_payload)
    assert len(slices) == 2
    assert slices[0].sub_account_key == ""
    assert slices[0].payload["currency"] == "HKD"
    assert slices[0].payload.get("opening_balance") is None
    assert slices[0].payload.get("closing_balance") == "18364.12"
    assert len(slices[0].payload["transactions"]) == 1
    assert slices[1].sub_account_key == "7323:USD"
    assert slices[1].payload["currency"] == "USD"
    assert "opening_balance" not in slices[1].payload
    assert len(slices[1].payload["transactions"]) == 1

    balanced_multiccy = {
        "institution": "OCBC",
        "account_last4": "4455",
        "currency": "SGD",
        "balances": [
            {"currency": "SGD", "opening": "100.00", "closing": "110.00"},
            {"currency": "USD", "opening": "200.00", "closing": "220.00"},
        ],
        "transactions": [
            {"date": "2025-09-01", "amount": "10.00", "direction": "IN", "currency": "SGD"},
            {"date": "2025-09-02", "amount": "20.00", "direction": "IN", "currency": "USD"},
        ],
    }
    balanced_slices = split_multi_account_extraction(balanced_multiccy)
    assert len(balanced_slices) == 1
    assert balanced_slices[0].sub_account_key == ""

    brokerage_payload = {
        "institution": "Futu",
        "account_last4": "9999",
        "currency": "USD",
        "positions": [{"symbol": "AAPL", "quantity": "1", "market_value": "200.00", "currency": "USD"}],
        "transactions": [
            {"date": "2025-09-01", "amount": "10.00", "direction": "IN", "currency": "HKD"},
            {"date": "2025-09-02", "amount": "20.00", "direction": "IN", "currency": "USD"},
        ],
    }
    brokerage_slices = split_multi_account_extraction(brokerage_payload)
    assert len(brokerage_slices) == 1
    assert brokerage_slices[0].sub_account_key == ""
