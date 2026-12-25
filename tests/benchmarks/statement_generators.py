"""The synthetic CSV statement that the browser journeys upload."""

from __future__ import annotations

from decimal import Decimal

_HEADER = (
    "Statement Currency,Statement Period Start,Statement Period End,"
    "Statement Opening Balance,Statement Closing Balance,Date,Description,Amount"
)


def _csv(
    ccy: str,
    start: str,
    end: str,
    opening: Decimal,
    delta: Decimal,
    txns: tuple[tuple[str, str, str], ...],
) -> bytes:
    closing = opening + delta
    prefix = f"{ccy},{start},{end},{opening:.2f},{closing:.2f}"
    lines = [_HEADER, *(f"{prefix},{d},{desc},{amt}" for d, desc, amt in txns)]
    return ("\n".join(lines) + "\n").encode("utf-8")


def generate_standard_operations_csv(
    opening_balance: Decimal = Decimal("10000.00"),
) -> bytes:
    return _csv(
        "SGD",
        "2025-04-01",
        "2025-04-30",
        opening_balance,
        Decimal("2800.00"),
        (
            ("2025-04-05", "CONSULTING SERVICES REVENUE", "5000.00"),
            ("2025-04-10", "COMMERCIAL OFFICE LEASE RENT", "-1500.00"),
            ("2025-04-15", "AWS CLOUD HOSTING AND SAAS", "-500.00"),
            ("2025-04-20", "BUSINESS CLIENT DINING DINNER", "-200.00"),
        ),
    )
