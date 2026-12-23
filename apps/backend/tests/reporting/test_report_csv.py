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


class _IncomeStatementModel(BaseModel):
    currency: str
    income: list[_LineModel]
    expenses: list[_LineModel]
    total_income: Decimal
    total_expenses: Decimal
    net_income: Decimal


class _CashFlowLineModel(BaseModel):
    subcategory: str
    amount: Decimal
    description: str | None = None


class _CashFlowSummaryModel(BaseModel):
    operating_activities: Decimal
    investing_activities: Decimal
    financing_activities: Decimal
    net_cash_flow: Decimal
    beginning_cash: Decimal
    ending_cash: Decimal


class _CashBridgeModel(BaseModel):
    opening_stock_adjustment: Decimal = Decimal("0.00")
    fx_effect: Decimal = Decimal("0.00")
    unclassified_cash: Decimal = Decimal("0.00")


class _CashFlowModel(BaseModel):
    currency: str
    operating: list[_CashFlowLineModel]
    investing: list[_CashFlowLineModel]
    financing: list[_CashFlowLineModel]
    summary: _CashFlowSummaryModel
    proof_reasons: list[str] = []
    proof_state: str = "proven"
    cash_bridge: _CashBridgeModel | None = None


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


def test_render_income_statement_csv_parity_and_quoting() -> None:
    is_dict = {
        "currency": "USD",
        "income": [{"name": 'Consulting, "Q1"', "amount": Decimal("2500.005")}],
        "expenses": [{"name": "Cloud Fees", "amount": Decimal("500.005")}],
        "total_income": Decimal("2500.005"),
        "total_expenses": Decimal("500.005"),
        "net_income": Decimal("2000.000"),
    }
    is_model = _IncomeStatementModel(**is_dict)
    csv_text = render_income_statement_csv(is_dict)
    assert csv_text == render_income_statement_csv(is_model)

    parsed = _rows(csv_text)
    assert parsed == [
        ["section", "account", "amount", "currency"],
        ["Income", 'Consulting, "Q1"', "2500.005", "USD"],
        ["Expenses", "Cloud Fees", "500.005", "USD"],
        ["Total Income", "", "2500.005", "USD"],
        ["Total Expenses", "", "500.005", "USD"],
        ["Net Income", "", "2000.000", "USD"],
    ]


def test_render_cash_flow_csv_parity_bridge_and_proof_states() -> None:
    cf_dict = {
        "currency": "SGD",
        "operating": [
            {"subcategory": "Salary", "amount": Decimal("3000.00"), "description": 'Payroll, "Jan"'},
        ],
        "investing": [{"subcategory": "ETF", "amount": Decimal("-500.00"), "description": None}],
        "financing": [],
        "summary": {
            "operating_activities": Decimal("3000.00"),
            "investing_activities": Decimal("-500.00"),
            "financing_activities": Decimal("0.00"),
            "net_cash_flow": Decimal("2500.00"),
            "beginning_cash": Decimal("100.00"),
            "ending_cash": Decimal("2650.00"),
        },
        "proof_reasons": ["opening_coverage_starts_after_period", "fx_rate_missing"],
        "proof_state": "unproven",
        "cash_bridge": {
            "opening_stock_adjustment": Decimal("50.00"),
            "fx_effect": Decimal("12.34"),
            "unclassified_cash": Decimal("-5.00"),
        },
    }
    cf_model = _CashFlowModel(**cf_dict)
    csv_text = render_cash_flow_csv(cf_dict)
    assert csv_text == render_cash_flow_csv(cf_model)

    parsed = _rows(csv_text)
    assert parsed[0] == ["section", "account", "amount", "currency", "description"]
    assert parsed[1] == ["Operating", "Salary", "3000.00", "SGD", 'Payroll, "Jan"']
    assert parsed[2] == ["Investing", "ETF", "-500.00", "SGD", ""]
    assert ["Known Beginning Cash", "", "100.00", "SGD", ""] in parsed
    assert [
        "Unclassified Cash Movement",
        "",
        "-5.00",
        "SGD",
        "Cash movement awaiting classification",
    ] in parsed
    assert [
        "Effect of Exchange Rate Changes",
        "",
        "12.34",
        "SGD",
        "Foreign currency cash revaluation and conversion effect",
    ] in parsed
    assert [
        "Opening balance adjustment",
        "",
        "50.00",
        "SGD",
        "Opening balance recorded after the selected period begins",
    ] in parsed
    assert [
        "Verification",
        "",
        "",
        "",
        "unproven: opening_coverage_starts_after_period, fx_rate_missing",
    ] in parsed

    proven_cf = {
        **cf_dict,
        "proof_reasons": [],
        "proof_state": "proven",
        "cash_bridge": {"opening_stock_adjustment": Decimal("0.00")},
    }
    proven_rows = _rows(render_cash_flow_csv(proven_cf))
    labels = [r[0] for r in proven_rows]
    assert "Beginning Cash" in labels and "Known Beginning Cash" not in labels
    assert "Opening balance adjustment" not in labels
    assert "Verification" not in labels
