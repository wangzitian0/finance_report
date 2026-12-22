"""Unit tests for CSV financial report renderers."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from io import StringIO

import pytest
from pydantic import BaseModel

from src.reporting.extension.report_csv import (
    render_balance_sheet_csv,
    render_cash_flow_csv,
    render_income_statement_csv,
)

pytestmark = pytest.mark.no_db


class _LineModel(BaseModel):
    name: str
    amount: Decimal


class _BalanceSheetModel(BaseModel):
    as_of_date: date | None = None
    currency: str
    assets: list[_LineModel]
    liabilities: list[_LineModel]
    equity: list[_LineModel]
    total_assets: Decimal
    total_liabilities: Decimal
    total_equity: Decimal
    net_income: Decimal = Decimal("0.00")
    unrealized_fx_gain_loss: Decimal = Decimal("0.00")
    cta_adjustment: Decimal = Decimal("0.00")
    net_worth_adjustment_gain_loss: Decimal = Decimal("0.00")


def _rows(csv_text: str) -> list[list[str]]:
    return list(csv.reader(StringIO(csv_text)))


def test_render_balance_sheet_csv_parity_precision_and_quoting() -> None:
    special_name = 'Bank, "Primary"\nMain'
    bs_dict = {
        "as_of_date": date(2026, 3, 31),
        "currency": "SGD",
        "assets": [{"name": special_name, "amount": Decimal("1234.5678")}],
        "liabilities": [{"name": "Card", "amount": Decimal("234.5678")}],
        "equity": [{"name": "Owner Equity", "amount": Decimal("1000.0000")}],
        "total_assets": Decimal("1234.5678"),
        "total_liabilities": Decimal("234.5678"),
        "total_equity": Decimal("1000.0000"),
        "net_income": Decimal("-50.25"),
        "unrealized_fx_gain_loss": Decimal("12.34"),
        "cta_adjustment": Decimal("1.11"),
        "net_worth_adjustment_gain_loss": Decimal("-3.20"),
    }
    bs_model = _BalanceSheetModel(**bs_dict)
    csv_from_dict = render_balance_sheet_csv(bs_dict)
    assert csv_from_dict == render_balance_sheet_csv(bs_model)

    parsed = _rows(csv_from_dict)
    assert parsed[0] == ["Balance Sheet", "2026-03-31", "", ""]
    assert parsed[1] == ["section", "account", "amount", "currency"]
    assert parsed[2] == ["Assets", special_name, "1234.5678", "SGD"]
    assert ["Unrealized FX Gain/Loss", "", "12.34", "SGD"] in parsed
    assert ["CTA Adjustment", "", "1.11", "SGD"] in parsed
    assert ["Net Worth Adjustment", "", "-3.20", "SGD"] in parsed
    assert parsed[-2] == ["Ending Total Equity", "", "960.0000", "SGD"]
    assert parsed[-1] == ["Total Liabilities and Equity", "", "1194.5678", "SGD"]

    bs_no_date = {
        "as_of_date": None,
        "currency": "USD",
        "assets": [],
        "liabilities": [],
        "equity": [],
        "total_assets": Decimal("0.00"),
        "total_liabilities": Decimal("0.00"),
        "total_equity": Decimal("0.00"),
        "net_income": Decimal("0.00"),
        "unrealized_fx_gain_loss": Decimal("0.00"),
        "cta_adjustment": Decimal("0.00"),
        "net_worth_adjustment_gain_loss": Decimal("0.00"),
    }
    parsed_no_date = _rows(render_balance_sheet_csv(bs_no_date))
    assert parsed_no_date[0] == ["section", "account", "amount", "currency"]
    labels = [r[0] for r in parsed_no_date]
    assert "Unrealized FX Gain/Loss" not in labels
    assert "CTA Adjustment" not in labels
    assert "Net Worth Adjustment" not in labels
