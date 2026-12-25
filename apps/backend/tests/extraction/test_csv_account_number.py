"""The account that a CSV export says it is of."""

from __future__ import annotations

import pytest

from src.extraction.extension._csv import _stated_account_last4

pytestmark = pytest.mark.uc("UC-07")


@pytest.mark.parametrize(
    ("preamble", "last4"),
    [
        ("Account Details For:,DBS Multiplier Account 012-345678-9\n", "6789"),
        ("Account details for:,360 Account 501-234567-001\nAvailable Balance:,4000.00\n", "7001"),
        ("Account Number: 0987654321\n", "4321"),
        ('"Account No.","XXXX-XXXX-1234"\n', "1234"),
        ("Card Number,4111 11** **** 1111\n", "1111"),
        ("账号:[6222****1234]\n", "1234"),
        ("Account Balance:,1234.56\nStatement as at:,2026-05-31\n", None),
        ("Account Details From 2026-05-01 To 31-05-2026\n", None),
        ("Account Type:,Savings 2026\n", None),
        ("Account Number: 0987654321\nAccount Number: 1234567890\n", None),
        ("", None),
    ],
)
def test_the_lines_above_the_table(preamble: str, last4: str | None) -> None:
    assert _stated_account_last4(preamble, ["Date", "Amount"], [{"Date": "2026-05-01", "Amount": "1234.00"}]) == last4


@pytest.mark.parametrize(
    ("header", "values", "last4"),
    [
        ("Account Number", ["001-23456-7", "001-23456-7"], "4567"),
        ("Account #", ["-31003", "-31003"], "1003"),
        ("Card No.", ["XXXX1234", "XXXX9999"], None),
        ("Payee Account Number", ["001-23456-7", "001-23456-7"], None),
        ("对方账号", ["6222021234", "6222021234"], None),
        ("Account Number", ["", ""], None),
    ],
)
def test_a_column(header: str, values: list[str], last4: str | None) -> None:
    rows = [{"Date": "2026-05-01", header: value} for value in values]

    assert _stated_account_last4("", ["Date", header], rows) == last4
