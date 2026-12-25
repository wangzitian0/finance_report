"""The one-household measurement: its truth ledger, its scores and when it refuses to report.

The measurement itself runs against a real backend in the ``backend-integration`` job. Here the
instrument is checked: the ledger holds the cases it claims, its arithmetic agrees with figures
worked out by hand, and a set of books with a known defect gets the number that names it.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import csv
import dataclasses
import io
import json
import threading
import zipfile
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import fitz
import httpx
import pytest
import yaml

from common.testing import board_baseline
from common.testing import household_book as book
from common.testing import household_cards as cards
from common.testing import household_ledger as truth
from common.testing import household_pdf as pdf
from common.testing import household_public
from common.testing.household_client import (
    Books,
    RunFailed,
    StatementOutcome,
    UserStep,
    _Household,
)
from common.testing.household_stub import ModelStub
from tests.tooling.household_public_sample import SAMPLE

ROOT = Path(__file__).resolve().parents[2]
LEDGER = truth.load_ledger()
ZERO = Decimal("0")


def _money(value: str) -> Decimal:
    return Decimal(value)


def _statement(statement_id: str) -> truth.Statement:
    return next(s for s in LEDGER.statements if s.id == statement_id)


def _csv_rows(statement: truth.Statement) -> list[dict[str, str]]:
    lines = truth.render_statement(LEDGER, statement).decode().splitlines()
    return list(csv.DictReader(io.StringIO("\n".join(lines[2:]))))


# --- The ledger ----------------------------------------------------------------------------------


def test_the_household_has_the_accounts_and_months_the_owner_asked_for() -> None:
    accounts = [a for a in LEDGER.accounts.values() if not a.brokerage]
    assert 4 <= len(accounts) <= 6
    assert sum(a.brokerage for a in LEDGER.accounts.values()) == 1
    assert sum(a.currency == "SGD" and not a.card for a in accounts) >= 2
    assert any(a.currency == "USD" for a in accounts)
    assert any(a.card for a in accounts)
    assert {row.day.month for row in LEDGER.rows} == {1, 2, 3}
    assert len({s.holder for s in LEDGER.statements}) >= 3


def test_the_ledger_holds_every_case_it_exists_to_measure() -> None:
    legs: dict[str, list[truth.Row]] = {}
    for row in LEDGER.rows:
        legs.setdefault(row.event, []).append(row)
    moves = [rows for rows in legs.values() if rows[0].category == "TRANSFER"]
    repayments = [
        rows for rows in legs.values() if rows[0].category == "CARD_REPAYMENT"
    ]
    currencies = [{LEDGER.accounts[r.account].currency for r in rows} for rows in moves]

    assert {"SGD"} in currencies, "an own-account transfer in one currency"
    assert {"SGD", "USD"} in currencies, "an SGD to USD conversion"
    assert any(r.category == "FEES" for r in LEDGER.rows), "with a fee"
    assert any(len(rows) == 2 and rows[0].day != rows[1].day for rows in repayments), (
        "a card repayment on both statements, posted on different days"
    )
    assert any(
        rows[0].event in LEDGER.external and len(rows) == 1 for rows in repayments
    ), "a repayment to a card whose statement is not uploaded"

    shared: list[bool] = []  # one entry per shared row: is it worded the same?
    overlapping_export = False
    for index, first in enumerate(LEDGER.statements):
        for second in LEDGER.statements[index + 1 :]:
            if first.account != second.account:
                continue
            a, b = dict(LEDGER.listed(first)), dict(LEDGER.listed(second))
            both = a.keys() & b.keys()
            if first.end == second.start:
                shared += [a[row] == b[row] for row in both]
            elif len(both) > 1:
                overlapping_export = True
    assert True in shared and False in shared
    assert overlapping_export


def test_the_statements_are_pdf_files_and_at_least_one_is_a_csv_export() -> None:
    formats = {s.id: s.format for s in LEDGER.statements}
    assert formats["ocbc-savings-recent"] == formats["sc-paynow-2026-01"] == "csv"
    assert sum(f == "pdf" for f in formats.values()) >= 12
    assert {s.filename.rsplit(".", 1)[1] for s in LEDGER.statements} == {"pdf", "csv"}
    numbers = [a.number for a in LEDGER.accounts.values() if a.number]
    assert len({n[-4:] for n in numbers}) == len(numbers)


def test_mains_csv_inputs_and_expectations_are_kept_as_they_were() -> None:
    """The path that compares with main: statements that carry no account number."""
    ledger = truth.load_ledger(book.CSV_LEDGER)
    lines = truth.truth_lines(ledger)
    totals = truth.totals(ledger, lines)

    assert len(ledger.statements) == 18
    assert {s.format for s in ledger.statements} == {"csv"}
    assert [a.number for a in ledger.accounts.values()] == [""] * 6
    assert not any(a.brokerage for a in ledger.accounts.values())
    assert ledger.actions == ()
    assert totals[truth.INCOME_STATEMENT, "total income"] == _money("17412.40")
    assert totals["balance sheet 2026-03-31", "net worth"] == _money("35192.80")
    assert book.CSV_SEED == 7


def test_income_that_looks_like_a_transfer_stands_beside_the_transfer() -> None:
    """A commission and a refund of a transfer's amount, on its day or the next, elsewhere."""
    legs = [r for r in LEDGER.rows if r.category == "TRANSFER"]
    lookalikes = {
        r.event
        for r in LEDGER.rows
        if r.category not in truth.MOVE_CATEGORIES
        and any(
            r.amount == -leg.amount
            or (r.amount == leg.amount and r.account != leg.account)
            for leg in legs
            if abs((r.day - leg.day).days) <= 1
        )
    }
    assert {"bonus", "refund"} <= lookalikes


def test_the_truth_after_the_users_steps_drops_the_voided_and_moves_the_corrected() -> (
    None
):
    assert [a.kind for a in LEDGER.actions] == [
        truth.UPLOAD_AGAIN,
        truth.REPLACE_STATEMENT,
        truth.VOID_ENTRY,
        truth.CORRECT_CATEGORY,
    ]
    before = truth.truth_lines(LEDGER)
    after = truth.truth_lines(truth.after_actions(LEDGER))
    march = "balance sheet 2026-03-31"

    # The 149.90 pair of shoes is void: the card owes 140.05 - 149.90.
    assert after[march, "UOB Credit Card"] == _money("-9.85")
    assert after[truth.INCOME_STATEMENT, "expense SHOPPING"] == _money("59.00")
    # The 42.80 dinner of 02-17 was on a trip.
    assert before[truth.INCOME_STATEMENT, "expense TRAVEL"] == _money("243.00")
    assert after[truth.INCOME_STATEMENT, "expense TRAVEL"] == _money("285.80")
    assert after[truth.INCOME_STATEMENT, "expense DINING"] == _money("51.60")
    assert after[march, "DBS Current"] == before[march, "DBS Current"]


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ({"do": "void_entry", "event": "to-savings"}, "income and expenses only"),
        ({"do": "upload_again", "statement": "no-such"}, "not a statement"),
        (
            {"do": "correct_category", "event": "shoes", "category": "SHOPPING"},
            "not another category",
        ),
        ({"do": "export", "statement": "no-such"}, "unknown step"),
    ],
)
def test_a_step_that_the_truth_can_not_state_is_refused(
    action: dict[str, str], message: str
) -> None:
    data = _ledger_data()
    data["actions"] = [action]
    with pytest.raises(truth.LedgerError, match=message):
        truth.parse_ledger(data)


# --- The PDF statements --------------------------------------------------------------------------


def _pdf_documents(ledger: truth.Ledger = LEDGER) -> list[pdf.Document]:
    return [pdf.document(ledger, s) for s in ledger.statements if s.format == "pdf"]


def test_every_row_is_printed_once_between_the_opening_and_the_closing_balance() -> (
    None
):
    for printed in _pdf_documents():
        listed = LEDGER.listed(printed.statement)
        if LEDGER.accounts[printed.statement.account].brokerage:
            holdings = [p for page in printed.pages for p in page.positions]
            assert tuple(holdings) == printed.statement.positions
            continue
        rows = [r for page in printed.pages for r in page.rows]
        assert [(r.day, r.amount, r.text) for r in rows] == [
            (row.day, row.amount, text) for row, text in listed
        ], printed.statement.id
        opening = [p.opening for p in printed.pages if p.opening is not None][0]
        closing = [p.closing for p in printed.pages if p.closing is not None][-1]
        sign = -1 if printed.debt else 1
        moved = sum((r.amount for r in rows), ZERO)
        assert closing == opening + sign * moved, printed.statement.id
        assert [p.number for p in printed.pages] == list(
            range(1, len(printed.pages) + 1)
        )


def test_the_pdf_prints_what_each_page_says_it_prints() -> None:
    """Read back with PyMuPDF, which knows nothing of how the file was made."""
    for printed in _pdf_documents():
        data = pdf.render(printed)
        assert data == pdf.render(printed), "a second upload is the same file"
        with fitz.open(stream=data, filetype="pdf") as file:
            assert file.page_count == len(printed.pages), printed.statement.id
            for page, content in zip(file, printed.pages, strict=True):
                text = page.get_text()
                for row in content.rows:
                    assert row.text in text, printed.statement.id
                    assert f"{abs(row.amount):,.2f}" in text, printed.statement.id
                for balance in (content.opening, content.closing):
                    if balance is not None:
                        assert f"{balance:,.2f}" in text, printed.statement.id
            assert printed.account_number in file[0].get_text()


def test_the_institutions_lay_their_statements_out_differently() -> None:
    headers = {}
    for printed in (d for d in _pdf_documents() if d.statement.positions == ()):
        with fitz.open(stream=pdf.render(printed), filetype="pdf") as file:
            text = "\n".join(page.get_text() for page in file)
        headers[printed.institution] = tuple(
            word
            for word in (
                "Withdrawal",
                "Debit",
                "Amount",
                "CR",
                "Balance",
                "Minimum Payment",
            )
            if word in text
        )
    assert len(headers) == len(set(headers.values())) == 4
    # One account runs to more pages than one model call reads.
    assert max(len(d.pages) for d in _pdf_documents()) > 3


@pytest.mark.parametrize(
    ("scale", "gray", "encoding"),
    [
        (1.0, False, "png"),
        (1.6, False, "png"),
        (2.5, False, "png"),
        (1.25, True, "jpeg"),
    ],
)
def test_the_marker_of_a_page_is_read_from_its_image(
    scale: float, gray: bool, encoding: str
) -> None:
    printed = _pdf_documents()[5]
    with fitz.open(stream=pdf.render(printed), filetype="pdf") as file:
        read = [
            pdf.read_marker(
                page.get_pixmap(
                    matrix=fitz.Matrix(scale, scale),
                    colorspace=fitz.csGRAY if gray else fitz.csRGB,
                    alpha=False,
                ).tobytes(encoding)
            )
            for page in file
        ]
    assert read == [(printed.index, p.number) for p in printed.pages]


def test_an_image_without_a_marker_names_no_page() -> None:
    blank = fitz.open()
    blank.new_page()
    assert pdf.read_marker(blank[0].get_pixmap().tobytes("png")) is None


def test_every_statement_is_consistent_and_joined_statements_repeat_the_shared_day() -> (
    None
):
    for statement in LEDGER.statements:
        if LEDGER.accounts[statement.account].brokerage:
            continue
        rows = _csv_rows(statement)
        moved = sum(
            (
                Decimal(r.get("Credit") or r.get("Credit Amount") or "0")
                - Decimal(r.get("Debit") or r.get("Debit Amount") or "0")
                for r in rows
            ),
            ZERO,
        )
        opening = Decimal(rows[0]["Statement Opening Balance"])
        closing = Decimal(rows[0]["Statement Closing Balance"])
        assert opening + moved == closing, statement.id
        assert Decimal(rows[-1]["Balance"]) == closing, statement.id

    january, february = (
        _statement("dbs-current-2026-01"),
        _statement("dbs-current-2026-02"),
    )
    assert january.end == february.start
    shared = [r for r in _csv_rows(january) if r["Transaction Date"] == "2026-02-01"]
    assert shared == [
        {**r, **{k: shared[0][k] for k in r if k.startswith("Statement ")}}
        for r in _csv_rows(february)
        if r["Transaction Date"] == "2026-02-01"
    ]
    # The second statement opens at 00:00 of the shared day: before the shared row.
    before = LEDGER.balance("dbs_current", february.start - timedelta(days=1))
    assert Decimal(_csv_rows(february)[0]["Statement Opening Balance"]) == before


def test_the_other_upload_order_brings_months_of_every_account_out_of_order() -> None:
    """Otherwise the second run repeats the first and "what the order changed" reads as nothing."""
    order = book.shuffled([s.id for s in LEDGER.statements], book.SEED)
    position = {statement_id: index for index, statement_id in enumerate(order)}
    for key in LEDGER.accounts:
        months = [s.id for s in LEDGER.statements if s.account == key]
        if len(months) > 1:
            arrived = [position[m] for m in months]
            assert arrived != sorted(arrived), key


def test_the_truth_agrees_with_figures_worked_out_by_hand() -> None:
    lines = truth.truth_lines(LEDGER)
    totals = truth.totals(LEDGER, lines)
    january, march = "balance sheet 2026-01-31", "balance sheet 2026-03-31"
    # 12000 - 2200 - 600 + 5800 - 1000 - 245.25
    assert lines[january, "DBS Current"] == _money("13754.75")
    # The bank has paid 245.25 that the card posts on 02-02.
    assert lines[january, truth.IN_TRANSIT] == _money("245.25")
    # Only the card whose statement is missing is still on the way.
    assert lines[march, truth.IN_TRANSIT] == _money("350.00")
    # 2000 + 1000 - 3 * 12 - 180 = 2784 USD at 1.35
    assert lines[march, "Citibank USD"] == _money("3758.40")
    # 600 + 101.45 + 38.60 - 600 - 197: the debt left on the card
    assert lines[march, "UOB Credit Card"] == _money("140.05")
    # 3 * 5800 + 4.10 + 3.85 + 4.45
    # ... and the 1000.00 commission and the 500.00 refund that look like transfers
    assert totals[truth.INCOME_STATEMENT, "total income"] == _money("18912.40")
    # 180 USD at 1.35, and the three savings accounts plus 2000 USD before any row
    assert lines[truth.INCOME_STATEMENT, "expense TRAVEL"] == _money("243.00")
    assert lines[truth.CASH_FLOW, "beginning cash"] == _money("26600.00")


def test_a_brokerage_account_is_worth_what_its_latest_statement_lists() -> None:
    lines = truth.truth_lines(LEDGER)
    # (524.00 + 506.00) * 1.35, then the prices of March: (536.00 + 510.00) * 1.35
    assert lines["balance sheet 2026-01-31", "Moomoo"] == _money("1390.50")
    assert lines["balance sheet 2026-03-31", "Moomoo"] == _money("1412.10")
    assert LEDGER.balance("moomoo", date(2026, 1, 30)) == ZERO
    # Holdings are not cash, and a change of price is not income.
    assert lines[truth.CASH_FLOW, "beginning cash"] == _money("26600.00")
    totals = truth.totals(LEDGER, lines)
    assert totals[truth.INCOME_STATEMENT, "total income"] == _money("18912.40")


def test_the_broker_statement_prints_its_holdings_and_the_stub_reads_them() -> None:
    statement = _statement("moomoo-2026-01")
    printed = pdf.document(LEDGER, statement)
    text = "".join(
        page.get_text()
        for page in fitz.open(stream=pdf.render(printed), filetype="pdf")
    )
    for position in statement.positions:
        assert position.symbol in text
        assert f"{position.market_value:,.2f}" in text

    stub = ModelStub(LEDGER)
    stub.begin()
    answer = json.loads(
        stub.reply(
            "You are a brokerage / securities statement parser.", _images(printed, [1])
        )
        or ""
    )
    assert answer["account_last4"] == printed.last4
    assert answer["snapshot_date"] == "2026-01-31"
    assert [
        (p["symbol"], p["quantity"], p["market_value"], p["cost_basis"])
        for p in answer["positions"]
    ] == [
        (p.symbol, str(p.quantity), f"{p.market_value:.2f}", f"{p.cost_basis:.2f}")
        for p in statement.positions
    ]
    assert stub.calls["extraction positions"] == 1


def test_every_converted_amount_is_exact_to_the_cent() -> None:
    """A product and the truth can then differ by a rate or a row, never by rounding."""
    for row in LEDGER.rows:
        currency = LEDGER.accounts[row.account].currency
        if currency != LEDGER.base_currency:
            exact = row.amount * LEDGER.rates[currency]
            assert LEDGER.base_amount(row) == exact, row.event


def test_net_worth_is_the_opening_worth_plus_what_was_earned_less_what_was_spent() -> (
    None
):
    lines = truth.truth_lines(LEDGER)
    totals = truth.totals(LEDGER, lines)
    opening = sum(
        (LEDGER.to_base(a.opening, a.currency) for a in LEDGER.accounts.values()), ZERO
    )
    # What the holdings are worth is wealth that no income event states.
    held = lines["balance sheet 2026-03-31", "Moomoo"]
    assert (
        totals["balance sheet 2026-03-31", "net worth"]
        == opening + totals[truth.INCOME_STATEMENT, "net income"] + held
    )


def _bank_balances(day: date) -> Decimal:
    return sum(
        (
            LEDGER.to_base(LEDGER.balance(a.key, day), a.currency)
            for a in LEDGER.accounts.values()
            if not a.card and not a.brokerage
        ),
        ZERO,
    )


@pytest.mark.parametrize(
    ("day", "on_the_way"),
    [
        # The bank has repaid the card; the card posts it on 02-02.
        (date(2026, 1, 31), "245.25"),
        # SGD has left for the USD account; the dollars arrive on 02-11.
        (date(2026, 2, 10), "1350.00"),
        # 350.00 went to a card whose statement was never uploaded: it is gone.
        (date(2026, 2, 28), "0"),
    ],
)
def test_money_between_two_uploaded_accounts_is_cash_and_money_sent_away_is_not(
    day: date, on_the_way: str
) -> None:
    assert truth.cash(LEDGER, day) == _bank_balances(day) + _money(on_the_way)


def test_cash_flow_counts_the_money_that_is_between_two_accounts_at_the_end() -> None:
    until_january = dataclasses.replace(LEDGER, end=date(2026, 1, 31))

    lines = truth.truth_lines(until_january)

    assert lines[truth.CASH_FLOW, "ending cash"] == _bank_balances(
        date(2026, 1, 31)
    ) + _money("245.25")
    # The balance sheet keeps the 350.00 as money of the household that is no cash.
    march = "balance sheet 2026-03-31"
    assert truth.truth_lines(LEDGER)[march, truth.IN_TRANSIT] == _money("350.00")
    assert truth.cash(LEDGER, LEDGER.end) == _bank_balances(LEDGER.end)


def _broker_statement(data: dict[str, Any]) -> dict[str, Any]:
    return next(s for s in data["statements"] if s["id"] == "moomoo-2026-01")


def _ledger_data() -> dict[str, Any]:
    return yaml.safe_load(truth.LEDGER_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda d: d["accounts"][0].update(opening=12000.0), "quoted string"),
        (
            lambda d: d["events"][0].update(category="SALARIES"),
            "unknown category",
        ),
        (
            lambda d: d["statements"].pop(0),
            "no statement lists",
        ),
        (
            lambda d: next(e for e in d["events"] if e["id"] == "to-savings")["rows"][
                1
            ].update(amount="499.00"),
            "add up to nothing",
        ),
        (
            lambda d: _broker_statement(d)["positions"][0].update(market_value="1.00"),
            "quantity times price",
        ),
        (
            lambda d: _broker_statement(d).pop("positions"),
            "lists its holdings",
        ),
        (
            lambda d: d["events"][0]["rows"][0].update(account="moomoo"),
            "has no rows",
        ),
    ],
)
def test_a_ledger_that_can_not_be_a_households_books_is_refused(
    damage: Any, message: str
) -> None:
    data = _ledger_data()
    damage(data)
    with pytest.raises(truth.LedgerError, match=message):
        truth.parse_ledger(data)


# --- The scores ----------------------------------------------------------------------------------


def _entry(
    entry_id: str, day: str, memo: str, *lines: tuple[str, str, Decimal, str]
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "entry_date": day,
        "memo": memo,
        "status": "posted",
        "lines": [
            {
                "account_id": account,
                "direction": direction,
                "amount": str(amount),
                "currency": currency,
            }
            for account, direction, amount, currency in lines
        ],
    }


def _category_account(category: str) -> tuple[str, str]:
    """The name and type of the account the product books one category to."""
    side = "Income" if category in truth.INCOME_CATEGORIES else "Expense"
    other = {"OTHER_EXPENSE": "Other", "OTHER_INCOME": "Other", "REFUND": "Refunds"}
    title = other.get(category, category.title())
    return f"{side} - {title}", side.upper()


def _perfect_books(ledger: truth.Ledger = LEDGER) -> Books:
    """What the public API would answer if the product booked the household exactly."""
    books = Books(order=[s.id for s in ledger.statements])
    books.statements = [
        StatementOutcome(s.id, uploaded=True, parsed=True, approved=True)
        for s in ledger.statements
    ]
    books.held = {key: {key} for key in ledger.accounts}
    books.accounts = {
        key: {"name": a.name, "type": "LIABILITY" if a.card else "ASSET"}
        for key, a in ledger.accounts.items()
    }
    books.accounts["processing"] = {"name": book.PROCESSING, "type": "ASSET"}
    for index, row in enumerate(ledger.rows):
        currency = ledger.accounts[row.account].currency
        direction = "DEBIT" if row.amount > 0 else "CREDIT"
        other = "CREDIT" if row.amount > 0 else "DEBIT"
        counter = "processing"
        if row.category not in truth.MOVE_CATEGORIES:
            counter, kind = _category_account(row.category)
            books.accounts[counter] = {"name": counter, "type": kind}
        books.entries.append(
            _entry(
                f"e{index}",
                row.day.isoformat(),
                row.text,
                (row.account, direction, abs(row.amount), currency),
                (counter, other, abs(row.amount), currency),
            )
        )

    lines = truth.truth_lines(ledger)
    totals = truth.totals(ledger, lines)
    for day in ledger.checkpoints():
        report = truth.balance_sheet_key(day)
        assets = [
            {
                "account_id": a.key,
                "name": a.name,
                "amount": str(lines[report, a.name]),
            }
            for a in ledger.accounts.values()
            if not a.card
        ]
        assets.append(
            {
                "account_id": "processing",
                "name": book.PROCESSING,
                "amount": str(lines[report, truth.IN_TRANSIT]),
            }
        )
        books.balance_sheets[day] = {
            "assets": assets,
            "liabilities": [
                {
                    "account_id": a.key,
                    "name": a.name,
                    "amount": str(lines[report, a.name]),
                }
                for a in ledger.accounts.values()
                if a.card
            ],
            "total_assets": str(totals[report, "total assets"]),
            "total_liabilities": str(totals[report, "total liabilities"]),
        }
    statement: dict[str, Any] = {"income": [], "expenses": []}
    for (report, line), value in lines.items():
        if report != truth.INCOME_STATEMENT:
            continue
        side, category = line.split(" ", 1)
        name = _category_account(category)[0]
        statement["income" if side == "income" else "expenses"].append(
            {"name": name, "amount": str(value)}
        )
    for total, key in (
        ("total income", "total_income"),
        ("total expenses", "total_expenses"),
        ("net income", "net_income"),
    ):
        statement[key] = str(totals[truth.INCOME_STATEMENT, total])
    books.income_statement = statement
    books.cash_flow = {
        "summary": {
            "beginning_cash": str(lines[truth.CASH_FLOW, "beginning cash"]),
            "ending_cash": str(lines[truth.CASH_FLOW, "ending cash"]),
        }
    }
    return books


def test_books_that_match_the_household_score_zero() -> None:
    result = book.score(LEDGER, _perfect_books())
    assert result["difference_amount"] == "0.00"
    assert result["unexplained"]["total"] == "0.00"
    assert result["accounts_with_wrong_balance"] == []
    assert result["events"]["counted_twice"] == []
    assert result["events"]["missed"] == []
    assert result["events"]["booked_without_a_row"] == []
    assert result["figures_compared"] > 30


@pytest.mark.parametrize("rate", ["1", "0.740741"], ids=["one to one", "inverted"])
def test_a_wrong_exchange_rate_changes_the_converted_figures(rate: str) -> None:
    """Exact figures, not a floor: the SGD assets stay large under either wrong rate."""
    converted_wrongly = dataclasses.replace(LEDGER, rates={"USD": Decimal(rate)})

    result = book.score(LEDGER, _perfect_books(converted_wrongly))

    wrong = {
        (f["report"], f["line"])
        for f in result["figures"]
        if f["truth"] != f["product"]
    }
    end = "balance sheet 2026-03-31"
    assert result["accounts_with_wrong_balance"] == ["Citibank USD", "Moomoo"]
    assert (end, "Citibank USD") in wrong
    # The two legs of the SGD to USD conversion no longer cancel.
    assert (end, truth.IN_TRANSIT) in wrong
    assert (truth.INCOME_STATEMENT, "expense TRAVEL") in wrong
    assert (truth.CASH_FLOW, "ending cash") in wrong


def test_a_row_booked_twice_is_counted_although_a_gap_adjustment_keeps_the_balance() -> (
    None
):
    """Balances alone would call these books right."""
    books = _perfect_books()
    shared = next(e for e in books.entries if e["memo"] == "PAYNOW TO HUI LING")
    books.entries.append({**copy.deepcopy(shared), "id": "again"})
    books.entries.append(
        _entry(
            "gap",
            "2026-02-01",
            f"{book.GAP_MEMO} (2026-02-01 to 2026-02-01)",
            ("sc_paynow", "DEBIT", Decimal("120.00"), "SGD"),
            ("gap-equity", "CREDIT", Decimal("120.00"), "SGD"),
        )
    )
    books.accounts["gap-equity"] = {"name": "Unexplained", "type": "EQUITY"}
    for line in books.income_statement["expenses"]:
        if line["name"] == "Expense - Other":
            line["amount"] = str(Decimal(line["amount"]) + 120)
    books.income_statement["total_expenses"] = str(
        Decimal(books.income_statement["total_expenses"]) + 120
    )

    result = book.score(LEDGER, books)

    expected, booked = result["events"]["expense_events"]
    assert result["accounts_with_wrong_balance"] == []
    assert result["events"]["counted_twice"] == [
        "Standard Chartered PayNow 2026-02-01 -120.00"
    ]
    assert booked == expected + 1
    assert result["unexplained"]["statement gap adjustments"] == "120.00"
    assert result["difference_amount"] == "120.00"


def test_a_row_booked_under_another_category_is_listed() -> None:
    books = _perfect_books()
    assert book.score(LEDGER, books)["events"]["other_category"] == []

    books.accounts["Expense - Dining"] = {"name": "Expense - Dining", "type": "EXPENSE"}
    entry = next(
        e
        for e in books.entries
        if (e["entry_date"], e["memo"]) == ("2026-01-05", "GREENLEAF MARKET ORCHARD")
    )
    entry["lines"][1]["account_id"] = "Expense - Dining"

    assert book.score(LEDGER, books)["events"]["other_category"] == [
        "UOB Credit Card 2026-01-05 -82.35: GROCERIES booked as DINING"
    ]


def test_household_accounts_that_share_a_product_account_are_matched_together() -> None:
    books = _perfect_books()
    for entry in books.entries:
        for line in entry["lines"]:
            if line["account_id"] == "dbs_savings":
                line["account_id"] = "dbs_current"
    books.held["dbs_current"] = {"dbs_current", "dbs_savings"}
    del books.held["dbs_savings"]

    events = book.event_counts(LEDGER, books)

    assert events["missed"] == []
    assert events["counted_twice"] == []
    assert events["booked_without_a_row"] == []


def test_auto_fills_account_of_one_currency_is_read_as_other_spending() -> None:
    books = _perfect_books()
    for line in books.income_statement["expenses"]:
        if line["name"] == "Expense - Other":
            line["name"] = "General Expense (SGD)"
    assert book.score(LEDGER, books)["difference_amount"] == "0.00"


def test_a_row_is_matched_once_and_only_near_its_date() -> None:
    day = LEDGER.start
    rows = [(day, Decimal("-5.00")), (day, Decimal("-5.00"))]
    assert book.match_rows(rows, rows) == ([], [], [])
    late = (day + timedelta(days=book.DATE_TOLERANCE_DAYS), Decimal("-5.00"))
    assert book.match_rows(rows[:1], [late]) == ([], [], [])
    far = (day + timedelta(days=book.DATE_TOLERANCE_DAYS + 1), Decimal("-5.00"))
    assert book.match_rows(rows[:1], [far]) == (rows[:1], [], [far])
    assert book.match_rows(rows[:1], rows) == ([], rows[:1], [])


def test_there_is_no_report_when_a_declared_statement_was_not_uploaded() -> None:
    books = _perfect_books()
    books.statements[0].uploaded = False
    with pytest.raises(RunFailed, match="uploaded 20 of 21"):
        book.score(LEDGER, books)


@pytest.mark.parametrize("empty", ["approvals", "entries"])
def test_there_is_no_report_when_nothing_reached_the_books(empty: str) -> None:
    books = _perfect_books()
    if empty == "entries":
        books.entries = []
    else:
        for outcome in books.statements:
            outcome.approved = False
    with pytest.raises(RunFailed, match="nothing to compare"):
        book.score(LEDGER, books)


def test_there_is_no_report_when_the_truth_states_no_figure() -> None:
    with pytest.raises(RunFailed, match="nothing can be compared"):
        book.weighted_difference({}, {})


def test_the_command_fails_without_a_report_when_there_is_no_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_measurement(ledger: truth.Ledger, seed: int) -> None:
        raise RunFailed("the backend was not healthy")

    monkeypatch.setattr(book, "measure", no_measurement)
    report = tmp_path / "household_book.json"
    assert book.main(["--json", str(report)]) == 1
    assert "no measurement" in capsys.readouterr().err
    assert not report.exists()


LABELS = [label for path in book.PATHS for label in book._labels(path)]


def _report(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": book.SCHEMA_VERSION,
        "ledger": {"accounts": 6, "period": "three months"},
        "stubbed": list(book.STUBBED),
        "runs": dict.fromkeys(LABELS, run),
        "functions": _shares(50),
        "seconds": 100.0,
        "order_difference": {
            path: book.order_difference(run, run) for path in book.PATHS
        },
    }


def _run() -> dict[str, Any]:
    after = truth.after_actions(LEDGER)
    return {
        **book.score(LEDGER, _perfect_books()),
        "model_calls": {"classify": 1},
        "model_rows": {"rows the ledger answers": 1, "answered by the stub": 1},
        "after": {
            **book.score(after, _perfect_books(after)),
            "user_steps_taken": [
                {"step": "void_entry shoes", "done": True, "note": ""}
            ],
        },
    }


def _shares(total: int) -> dict[str, dict[str, int]]:
    shares = {
        area: {"executed": 1, "functions": 10} for area in book.household_coverage.AREAS
    }
    shares["total"] = {"executed": total, "functions": 100}
    return shares


def test_the_report_shows_the_change_against_an_earlier_one() -> None:
    run = _run()
    worse = copy.deepcopy(run)
    worse["difference_amount"] = "120.00"
    worse["events"]["counted_twice"] = ["a row"]

    page = book.render(_report(run), json.loads(json.dumps(_report(worse))), "")

    # The default path is the headline and the first column.
    assert (
        "| measure | default path | accounts by hand "
        "| delta to main, default path | delta to main, accounts by hand |" in page
    )
    assert "| amount-weighted difference | 0.00 | 0.00 | -120.00 | -120.00 |" in page
    assert "| events counted twice | 0 | 0 | -1 | -1 |" in page
    assert book.order_difference(run, worse) != []


def test_the_report_states_the_books_after_the_users_steps() -> None:
    page = book.render(_report(_run()), None, "no baseline")

    assert "### After what the user does next" in page
    assert "void_entry shoes" in page
    assert "| measure | default path | accounts by hand |" in page


def test_the_report_states_the_functions_the_run_executed_and_the_change() -> None:
    before, now = _report(_run()), _report(_run())
    now["functions"] = _shares(60)

    page = book.render(now, before, "")

    assert "| total | 60 of 100 | 60.0% | +10.0 points |" in page
    assert "| extraction | 1 of 10 | 10.0% | +0.0 points |" in page


def _csv_runs() -> dict[str, Any]:
    ledger = truth.load_ledger(book.CSV_LEDGER)
    run = {
        **book.score(ledger, _perfect_books(ledger)),
        "model_calls": {"classify": 1},
        "model_rows": {"rows the ledger answers": 1, "answered by the stub": 1},
    }
    return {
        "ledger": {"accounts": 6, "statements": 18, "period": "three months"},
        "inputs": "the files",
        "runs": {
            label: copy.deepcopy(run)
            for path in book.PATHS
            for label in book._labels(path)
        },
    }


def _main_report(csv_runs: dict[str, Any]) -> dict[str, Any]:
    """A report made before the CSV path existed: these inputs were the household."""
    runs = copy.deepcopy(csv_runs["runs"])
    for run in runs.values():
        run["difference_amount"] = "120.00"
        del run["events"]["other_category"]
    return {**_report(_run()), "runs": runs, "measured_with": "main's harness"}


def test_the_csv_path_states_its_change_against_main_although_the_harness_changed() -> (
    None
):
    report = {**_report(_run()), "csv": _csv_runs(), "measured_with": "this harness"}
    main = _main_report(report["csv"])

    page = book.render(report, None, "no comparable baseline", earlier=main)

    section = page.split("### The same household from CSV exports")[1]
    section = section.split("### After what the user does next")[0]
    assert "delta to main, default path" in section
    assert "| amount-weighted difference | 0.00 | 0.00 | -120.00 | -120.00 |" in section
    assert "| rows booked under another category | 0 | 0 | n/a | n/a |" in section
    assert "the harness is not the one that made main's report" in section


@pytest.mark.parametrize("changed", ["truth", "order", "files"])
def test_the_csv_path_states_no_change_against_other_inputs(changed: str) -> None:
    report = {**_report(_run()), "csv": _csv_runs(), "measured_with": "one"}
    main = _main_report(report["csv"])
    first = main["runs"][book.DEFAULT_PATH]
    if changed == "truth":
        figure = next(f for f in first["figures"] if f["truth"] != "0.00")
        figure["truth"] = "1.00"
    elif changed == "order":
        first["upload_order"] = first["upload_order"][::-1]
    else:
        main["csv"] = {"runs": main["runs"], "inputs": "other files"}

    page = book.render(report, None, "", earlier=main)

    section = page.split("### The same household from CSV exports")[1]
    section = section.split("### After what the user does next")[0]
    assert "delta to main," not in section
    assert "measured other statements, another upload order or another truth" in section


@pytest.mark.parametrize("same_instrument", [True, False])
def test_a_delta_is_shown_only_against_a_report_of_the_same_instrument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_instrument: bool
) -> None:
    run = _run()
    monkeypatch.setattr(book, "measure", lambda ledger, seed: _report(run))
    first, second = tmp_path / "main.json", tmp_path / "change.json"
    page = tmp_path / "change.md"
    assert (
        book.main(["--json", str(first), "--markdown", str(tmp_path / "main.md")]) == 0
    )
    if not same_instrument:
        other = json.loads(first.read_text())
        other["measured_with"] = "0" * 64
        first.write_text(json.dumps(other))

    argv = ["--json", str(second), "--markdown", str(page), "--previous", str(first)]
    assert book.main(argv) == 0

    text = page.read_text()
    assert ("delta to main" in text) is same_instrument
    assert ("another ledger, harness or stub" in text) is not same_instrument


def test_a_change_to_the_ledger_the_harness_or_the_stub_ends_the_comparison(
    tmp_path: Path,
) -> None:
    sources = [truth.LEDGER_PATH, *book.HARNESS]
    assert [path.name for path in sources] == [
        "ledger.yaml",
        "household_ledger.py",
        "household_client.py",
        "household_book.py",
        "household_stub.py",
        "household_pdf.py",
        "household_coverage.py",
        "household_public.py",
        "household_cards.py",
        "ledger_csv.yaml",
        "card_cases.yaml",
        "base_generator.py",
        "household_chase.yaml",
        "household_citibank.yaml",
        "household_dbs.yaml",
        "household_moomoo.yaml",
        "household_ocbc.yaml",
        "household_uob.yaml",
        "household_wells.yaml",
    ]
    copies = []
    for source in sources:
        copies.append(tmp_path / source.name)
        copies[-1].write_bytes(source.read_bytes())
    seen = {book.measurement_digest(copies[0], copies[1:])}
    assert seen == {book.measurement_digest(truth.LEDGER_PATH)}

    for changed in copies:
        changed.write_bytes(changed.read_bytes() + b"# changed\n")
        seen.add(book.measurement_digest(copies[0], copies[1:]))

    assert len(seen) == len(sources) + 1


# --- The review page ------------------------------------------------------------------------------


def _household(handler: Any, *, by_hand: bool = False) -> _Household:
    client = httpx.Client(
        base_url="http://product", transport=httpx.MockTransport(handler)
    )
    return _Household(client, LEDGER, Books(order=[]), by_hand)


def test_the_default_path_leaves_the_account_to_the_page() -> None:
    def no_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    household = _household(no_request)

    assert household.choose_account("dbs_savings") is None
    assert household.books.steps == {}


@pytest.mark.parametrize(
    ("suffix", "number", "chosen"),
    [
        ("••1111", None, "other"),
        ("••1111", "2222", None),
        ("••1111", "1111", "other"),
        ("xx1111", "1111", "other"),
        ("001-900-1111", "1111", "other"),
        ("1111-0001", "1111", None),
    ],
)
def test_the_form_preselects_only_an_account_that_shows_the_stated_number(
    suffix: str, number: str | None, chosen: str | None
) -> None:
    institution = LEDGER.accounts["dbs_savings"].institution
    held = {"id": "other", "name": f"{institution} {suffix}", "type": "ASSET"}
    accounts = {"items": [{**held, "currency": "SGD"}], "total": 1}
    household = _household(lambda request: httpx.Response(200, json=accounts))

    review = {
        "currency": "SGD",
        "account_last4": number,
        "custody_account_type": "ASSET",
    }
    assert household.preselected_account("dbs_savings", review) == chosen


@pytest.mark.parametrize(
    ("matched_account", "answer", "posted"),
    [
        ("dbs_current", "rejected", "/statements/new/rejections"),
        ("ocbc_savings", "", "/statements/new/conflict-resolutions"),
    ],
    ids=["the same account", "another account"],
)
def test_flagged_rows_are_answered_as_the_dialog_says(
    matched_account: str, answer: str, posted: str
) -> None:
    posts: list[str] = []
    match = {"statement_id": "old", "account_name": "DBS", "matched_rows": 3}

    def product(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(
            200, json={"other_statement_matches": [match], "resolved": False}
        )

    household = _household(product)
    household.sources["old"] = matched_account

    problem = household.flagged_rows(
        _statement("dbs-current-2026-01"), "/statements/new"
    )

    assert problem.startswith(answer) and bool(problem) is bool(answer)
    assert posts == [posted]
    assert household.books.steps["flagged: other statement matches"] == 1


# --- The stubbed model ---------------------------------------------------------------------------


def test_the_stubbed_model_answers_from_the_ledger_and_reports_what_it_does_not_know() -> (
    None
):
    stub = ModelStub(LEDGER)
    base = {"direction": "OUT", "currency": "SGD"}
    rows = [
        {
            **base,
            "index": 0,
            "date": "2026-01-02",
            "amount": "2200.00",
            "description": "GIRO TEMBUSU RESIDENCES RENT JAN",
        },
        {
            **base,
            "index": 1,
            "date": "2026-02-19",
            "amount": "36.00",
            "description": "PAYNOW TO AH SENG",
        },
        {
            **base,
            "index": 2,
            "date": "2026-02-19",
            "amount": "36.00",
            "description": "a row of no statement",
        },
    ]
    prompt = "Classify each personal-finance transaction\n" + "\n".join(
        json.dumps(row) for row in rows
    )

    answers = json.loads(stub.reply(prompt) or "")

    assert [(a["index"], a["category"]) for a in answers] == [(0, "HOUSING")]
    assert [row["index"] for row in stub.unknown_rows] == [2]
    assert stub.reply("Score how similar these are") is None


def _prompt(statements: list[truth.Statement], ledger: truth.Ledger = LEDGER) -> str:
    """The classify prompt that asks about every row of these statements."""
    rows = []
    for statement in statements:
        for row, text in ledger.listed(statement):
            rows.append(
                {
                    "index": len(rows),
                    "direction": "IN" if row.amount > 0 else "OUT",
                    "description": text,
                    "date": row.day.isoformat(),
                    "amount": f"{abs(row.amount):.2f}",
                    "currency": ledger.accounts[statement.account].currency,
                }
            )
    return "Classify each personal-finance transaction\n" + "\n".join(
        json.dumps(row) for row in rows
    )


@pytest.mark.parametrize(
    ("stub_behaviour", "failure"),
    [
        ("answers", None),
        ("answers nothing", "answered 0 of the"),
        ("answers one statement", "rows the ledger answers; without an answer"),
        ("raises", "the model stub failed"),
    ],
)
def test_there_is_no_report_unless_the_stubbed_model_answered_every_row(
    monkeypatch: pytest.MonkeyPatch, stub_behaviour: str, failure: str | None
) -> None:
    """The product reads a failed model call as "no suggestion" and carries on."""
    second = household_public.build(
        household_public.parse(SAMPLE), date(2016, 9, 1), date(2016, 11, 30)
    )
    pages = {
        tuple(s.id for s in ledger.statements): [
            _rows_request(d) for d in _pdf_documents(ledger)
        ]
        for ledger in (LEDGER, truth.load_ledger(book.CSV_LEDGER), second.ledger)
    }
    # Which paths each book took, and whether the user acted on it.
    taken: dict[tuple[str, ...], list[tuple[bool, bool]]] = {}
    # The three books and the card cases are measured at the same time: none goes on until all have started.
    together = threading.Barrier(4, timeout=20)

    def measure_cards(taken_cases: Any, coverage_run: Any) -> list[str]:
        together.wait()
        return [case.id for case in taken_cases]

    @contextlib.contextmanager
    def backend(
        ledger: truth.Ledger, model_url: str, measure: Any = None
    ) -> Iterator[str]:
        together.wait()
        yield model_url

    def keep_books(
        url: str,
        ledger: truth.Ledger,
        order: Any,
        user: Any,
        *,
        by_hand: bool,
        actions: bool = False,
    ) -> Books:
        taken.setdefault(tuple(s.id for s in ledger.statements), []).append(
            (by_hand, actions)
        )
        statements = list(ledger.statements)
        asked = {
            "answers": _prompt(statements, ledger),
            "answers nothing": "Classify each personal-finance transaction\nno rows",
            "answers one statement": _prompt(statements[:1], ledger),
            "raises": _prompt(statements, ledger),
        }[stub_behaviour]
        with httpx.Client(base_url=url, trust_env=False) as client:
            body = {"messages": [{"role": "user", "content": asked}]}
            assert client.post("/chat/completions", json=body).status_code == 200
            if stub_behaviour == "answers":
                for request in pages[tuple(s.id for s in ledger.statements)]:
                    assert (
                        client.post("/chat/completions", json=request).status_code
                        == 200
                    )
            if stub_behaviour == "raises":
                broken = client.post("/chat/completions", content=b"not json")
                assert broken.status_code == 500
        books = _perfect_books(ledger)
        if actions:
            books.after = _perfect_books(truth.after_actions(ledger))
        return books

    monkeypatch.setattr(book, "running_backend", backend)
    monkeypatch.setattr(book, "keep_books", keep_books)
    monkeypatch.setattr(book, "_measure_cards", measure_cards)
    monkeypatch.setattr(
        book.household_coverage.Measure, "shares", lambda self: _shares(1)
    )
    monkeypatch.setattr(book.household_public, "load", lambda: second)

    if failure:
        with pytest.raises(RunFailed, match=f"default path: .*{failure}"):
            book.measure(LEDGER, 7)
        return
    report = book.measure(LEDGER, 7)

    assert list(report["runs"]) == list(report["csv"]["runs"]) == LABELS
    assert report["cards"] == list(CASES)
    assert list(report["public"]["runs"]) == LABELS
    household = taken.pop(tuple(s.id for s in LEDGER.statements))
    # The user's steps are taken once on each path, in the declared order, on the household only.
    assert household == [(False, True), (False, False), (True, True), (True, False)]
    others = [(False, False), (False, False), (True, False), (True, False)]
    assert list(taken.values()) == [others, others]
    assert [("after" in run) for run in report["runs"].values()] == [
        acted for _, acted in household
    ]
    for run in report["runs"].values():
        rows = run["model_rows"]
        assert rows["answered by the stub"] == rows["rows the ledger answers"] > 40


def _images(printed: pdf.Document, numbers: list[int]) -> list[bytes]:
    with fitz.open(stream=pdf.render(printed), filetype="pdf") as file:
        return [
            file[n - 1]
            .get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False)
            .tobytes("png")
            for n in numbers
        ]


def _long_statement() -> pdf.Document:
    return next(d for d in _pdf_documents() if len(d.pages) > 3)


PARSER = "You are a financial statement parser.\n"


def _rows_request(printed: pdf.Document) -> dict[str, Any]:
    """The request the product sends for the rows, or the holdings, of one statement."""
    asked = PARSER + "TRANSACTION ROWS EXTRACTION"
    if printed.statement.positions:
        asked = "You are a brokerage / securities statement parser."
    content: list[dict[str, Any]] = [{"type": "text", "text": asked}]
    for image in _images(
        printed, [p.number for p in printed.pages if p.rows or p.positions]
    ):
        url = "data:image/png;base64," + base64.b64encode(image).decode()
        content.append({"type": "image_url", "image_url": {"url": url}})
    return {"messages": [{"role": "user", "content": content}]}


def test_the_stubbed_model_reads_the_pages_it_was_sent() -> None:
    stub = ModelStub(LEDGER)
    printed = _long_statement()
    every = list(range(1, len(printed.pages) + 1))

    meta = json.loads(
        stub.reply(PARSER + "STAGE 1 — DOCUMENT METADATA", _images(printed, every))
        or ""
    )
    assert meta["account_last4"] == printed.last4
    assert meta["opening_balance"] == f"{printed.pages[0].opening:.2f}"
    assert meta["closing_balance"] == f"{printed.pages[0].closing:.2f}"
    assert meta["transactions"] == []

    rows = json.loads(
        stub.reply(PARSER + "TRANSACTION ROWS EXTRACTION", _images(printed, [3])) or ""
    )
    assert rows["opening_balance"] is None
    assert [(r["page"], r["description"]) for r in rows["transactions"]] == [
        (3, r.text) for r in printed.pages[2].rows
    ]
    first = printed.pages[2].rows[0]
    assert rows["transactions"][0] == {
        "date": first.day.isoformat(),
        "description": first.text,
        "amount": f"{abs(first.amount):.2f}",
        "direction": "IN" if first.amount > 0 else "OUT",
        "currency": printed.currency,
        "balance_after": f"{first.balance_after:.2f}",
        "page": 3,
    }


def test_the_stubbed_model_leaves_the_context_page_to_its_own_part() -> None:
    stub = ModelStub(LEDGER)
    printed = _long_statement()

    part = json.loads(
        stub.reply(
            PARSER + "PARTIAL DOCUMENT (2/2): page 1, included only as context",
            _images(printed, [1, 2, 3]),
        )
        or ""
    )

    assert {r["page"] for r in part["transactions"]} == {2, 3}


def test_the_stubbed_model_states_the_balances_printed_on_each_page() -> None:
    stub = ModelStub(LEDGER)
    printed = _long_statement()

    answer = json.loads(
        stub.reply(PARSER + "PAGE CHECKPOINTS CALIBER ONLY", _images(printed, [2, 3]))
        or ""
    )

    assert [(c["page"], c["row_count"]) for c in answer["page_checkpoints"]] == [
        (2, len(printed.pages[1].rows)),
        (3, len(printed.pages[2].rows)),
    ]
    assert answer["page_checkpoints"][0]["carried_forward_balance"] == (
        f"{printed.pages[1].carried_forward:.2f}"
    )


@pytest.mark.parametrize(
    ("read_pages", "failure"),
    [
        ("all", None),
        ("first", "pages whose rows or holdings no call asked for"),
        ("none", "pages whose rows or holdings no call asked for"),
    ],
)
def test_there_is_no_report_unless_every_page_with_rows_was_read(
    read_pages: str, failure: str | None
) -> None:
    stub = ModelStub(LEDGER)
    printed = _long_statement()
    statement = printed.statement
    numbers = [p.number for p in printed.pages if p.rows]
    if read_pages == "all":
        stub.reply(PARSER + "TRANSACTION ROWS EXTRACTION", _images(printed, numbers))
    elif read_pages == "first":
        stub.reply(
            PARSER + "TRANSACTION ROWS EXTRACTION", _images(printed, numbers[:1])
        )
    else:
        stub.reply(PARSER + "STAGE 1 — DOCUMENT METADATA", _images(printed, numbers))
    stub.reply(_prompt([statement]), [])

    if failure:
        with pytest.raises(RunFailed, match=failure):
            stub.check([statement.id])
        return
    assert stub.check([statement.id])["pdf pages with rows read"] == len(numbers)


def test_a_page_image_the_stub_can_not_name_fails_the_run() -> None:
    stub = ModelStub(LEDGER)
    blank = fitz.open()
    blank.new_page()

    assert stub.reply(PARSER, [blank[0].get_pixmap().tobytes("png")]) is None
    with pytest.raises(RunFailed, match="the model stub failed"):
        stub.check([LEDGER.statements[0].id])


# --- What the user does next ----------------------------------------------------------------------


def test_the_same_file_again_is_recorded_as_refused() -> None:
    uploads: list[bytes] = []

    def product(request: httpx.Request) -> httpx.Response:
        uploads.append(request.read())
        return httpx.Response(409, json={"detail": "Duplicate statement upload"})

    household = _household(product)
    action = truth.Action(truth.UPLOAD_AGAIN, statement="dbs-current-2026-01")

    assert household.act(action) == UserStep(
        "upload_again dbs-current-2026-01", True, "refused: 409"
    )
    assert len(uploads) == 1


def test_a_replaced_statement_is_deleted_and_the_same_file_uploaded() -> None:
    seen: list[str] = []

    def product(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "POST":
            return httpx.Response(422, json={"detail": "no"})
        return httpx.Response(200, json={})

    household = _household(product)
    household.uploads["citibank-usd-2026-02"] = "old"

    step = household.act(
        truth.Action(truth.REPLACE_STATEMENT, statement="citibank-usd-2026-02")
    )

    assert seen == ["DELETE /statements/old", "POST /statements"]
    assert (step.done, step.note) == (False, "upload 422: no")


def test_a_brokers_holdings_are_imported_as_the_page_button_does() -> None:
    """The statement is uploaded, its positions are imported, and the line is that account."""
    seen: list[tuple[str, str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = (
            json.loads(request.content)
            if request.content and "json" in request.headers.get("content-type", "")
            else None
        )
        seen.append((request.method, path, body))
        if path == "/statements":
            return httpx.Response(202, json={"id": "s1"})
        if path == "/statements/s1":
            return httpx.Response(
                200,
                json={
                    "id": "s1",
                    "status": "parsed",
                    "account_id": None,
                    "transactions": [],
                },
            )
        if path == "/statements/s1/runs":
            return httpx.Response(200, json={"items": []})
        if path == "/portfolio/brokerage-imports":
            return httpx.Response(200, json={"account_id": "broker-1"})
        return httpx.Response(404, json={})

    with httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(answer)
    ) as client:
        household = _Household(client, LEDGER, Books(order=[]), by_hand=False)
        outcome = household.put(_statement("moomoo-2026-01"))

    assert (outcome.parsed, outcome.approved, outcome.problem) == (True, True, "")
    assert ("POST", "/portfolio/brokerage-imports", {"statement_id": "s1"}) in seen
    assert household.books.held == {"broker-1": {"moomoo"}}


def test_voiding_picks_the_live_entry_of_the_row() -> None:
    shoes = next(r for r in LEDGER.rows if r.event == "shoes")
    voided: list[str] = []

    def entry(entry_id: str, status: str) -> dict[str, Any]:
        return _entry(
            entry_id,
            shoes.day.isoformat(),
            shoes.text,
            ("card", "CREDIT", -shoes.amount, "SGD"),
        ) | {"status": status}

    def product(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            voided.append(request.url.path)
            return httpx.Response(200, json={})
        items = [entry("gone", "void"), entry("live", "posted")]
        return httpx.Response(200, json={"items": items, "total": 2})

    step = _household(product).act(truth.Action(truth.VOID_ENTRY, event="shoes"))

    assert step.done
    assert voided == ["/journal-entries/live/voidings"]


def test_a_correction_names_the_transaction_of_the_row() -> None:
    dinner = next(r for r in LEDGER.rows if r.event == "dinner-02")
    posted: list[dict[str, str]] = []

    def product(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(json.loads(request.read()))
            return httpx.Response(201, json={})
        row = {
            "id": "txn-7",
            "txn_date": dinner.day.isoformat(),
            "description": dinner.text,
            "amount": str(-dinner.amount),
        }
        return httpx.Response(200, json={"status": "approved", "transactions": [row]})

    household = _household(product)
    household.uploads["uob-credit-card-2026-02"] = "s"
    action = truth.Action(truth.CORRECT_CATEGORY, event="dinner-02", category="TRAVEL")

    assert household.act(action).done
    assert posted == [{"transaction_id": "txn-7", "corrected_category": "TRAVEL"}]


@pytest.mark.parametrize(
    "kind", [truth.VOID_ENTRY, truth.CORRECT_CATEGORY, truth.REPLACE_STATEMENT]
)
def test_a_step_the_books_can_not_take_is_reported_not_skipped(kind: str) -> None:
    def product(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [], "total": 0, "transactions": []})

    step = _household(product).act(
        truth.Action(
            kind, statement="citibank-usd-2026-02", event="shoes", category="TRAVEL"
        )
    )

    assert step.done is False and step.note


# --- CI ------------------------------------------------------------------------------------------


def test_ci_measures_the_household_and_lets_a_run_without_a_measurement_fail() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    steps = {s.get("name"): s for s in workflow["jobs"]["backend-integration"]["steps"]}
    measure = steps["Measure one household, one set of books"]
    assert "-m common.testing.household_book" in measure["run"]
    assert "--previous" in measure["run"]
    assert "GITHUB_STEP_SUMMARY" in measure["run"]
    assert "if" not in measure and not measure.get("continue-on-error")
    assert "||" not in measure["run"]
    assert steps["Upload the household book"]["with"]["name"] == "household-book"
    assert steps["Upload the household book"]["with"]["if-no-files-found"] == "error"
    fetch = steps["Fetch the household book of main"]
    assert "--artifact household-book --member household_book.json" in fetch["run"]
    assert fetch["continue-on-error"] is True


def test_the_baseline_of_main_is_read_from_the_household_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("household_book.json", "{}")
        bundle.writestr("household_book.md", "")
    run = {"id": 7, "head_sha": "a" * 40, "created_at": "2026-05-01T00:00:00Z"}

    def fetch(path: str) -> bytes:
        if "/workflows/" in path:
            return json.dumps({"workflow_runs": [run]}).encode()
        if path.endswith("/zip"):
            return archive.getvalue()
        assert path.endswith("artifacts?name=household-book")
        artifact = {"id": 3, "name": "household-book", "expired": False}
        return json.dumps({"artifacts": [artifact]}).encode()

    argv = ["--repo", "o/r", "--out-dir", str(tmp_path)]
    argv += ["--artifact", "household-book", "--member", "household_book.json"]
    assert board_baseline.main(argv, fetch) == 0

    assert [p.name for p in tmp_path.iterdir()] == ["household_book.json"]
    assert "household-book baseline: main at aaaaaaaa" in capsys.readouterr().out


# --- The card cases ------------------------------------------------------------------------------

CASES = {case.id: case for case in cards.load_cases()}
REJECTED = (
    "bank-statement-rejected-in-review",
    "bank-statement-rejected-in-review-without-ai",
)


def _card_truth(case: str, given: set[str]) -> tuple[Decimal, Decimal, Decimal]:
    """(bank, card debt, expenses) of one case when the user has named the payment."""
    ledger = cards.known_ledger(CASES[case].ledger, given, {"payment"})
    lines = truth.truth_lines(ledger)
    end = truth.balance_sheet_key(ledger.end)
    assert lines[end, truth.IN_TRANSIT] == ZERO
    expenses = truth.totals(ledger, lines)[truth.INCOME_STATEMENT, "total expenses"]
    return lines[end, "DBS Savings"], lines[end, "UOB Credit Card"], expenses


def test_the_card_cases_hold_the_sequences_they_exist_to_measure() -> None:
    steps = {name: [kind for kind, _ in case.steps] for name, case in CASES.items()}
    assert cards.DELETE in steps["card-statement-deleted"]
    for name in REJECTED:
        kinds = steps[name]
        named, rejected = kinds.index(cards.NAME_CARD), kinds.index(cards.REJECT)
        # The page offers Reject only while a statement is in review, so it is not approved yet.
        assert named < rejected < len(kinds) - 1 - kinds[::-1].index(cards.APPROVE)
        assert kinds[:rejected].count(cards.APPROVE) == 1  # the card statement only
    assert cards.TURN_OFF in steps["bank-statement-rejected-in-review-without-ai"]
    refund = {
        row.event: row
        for row in CASES["refund-is-not-the-payment"].ledger.rows
        if row.account == "uob_card"
    }
    assert refund["refund"].amount == refund["payment"].amount


def test_the_truth_of_a_card_case_agrees_with_figures_worked_out_by_hand() -> None:
    # The refund is not the payment: 210 spent, 65 back and 65 paid, also before the card lists it.
    before = {"card-may", "bank-may"}
    assert _card_truth("refund-is-not-the-payment", before) == (
        _money("935"),
        _money("80"),
        _money("210"),
    )
    assert _card_truth("refund-is-not-the-payment", before | {"card-june"}) == (
        _money("935"),
        _money("80"),
        _money("210"),
    )
    # Without its statement the card holds only what was paid onto it.
    for case in ("card-statement-deleted", *REJECTED):
        assert _card_truth(case, {"bank-may"}) == (
            _money("815"),
            _money("-185"),
            ZERO,
        )
        assert _card_truth(case, {"bank-may", "card-may"}) == (
            _money("815"),
            _money("55"),
            _money("240"),
        )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"steps": [{"name_the_card": "purchase"}, {"measure": "x"}]},
            "not a payment to a card",
        ),
        ({"steps": [{"reject": "card-july"}, {"measure": "x"}]}, "not a statement"),
        ({"steps": [{"turn_off": "everything"}, {"measure": "x"}]}, "not a setting"),
        ({"steps": [{"forget": "card-may"}, {"measure": "x"}]}, "unknown step"),
        ({"steps": [{"upload": "card-may"}]}, "ends with a measurement"),
        ({"card_opening": "-1.00"}, "opens at nothing"),
    ],
)
def test_a_card_case_that_can_not_be_measured_is_refused(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    data = yaml.safe_load(cards.CASES_PATH.read_text(encoding="utf-8"))
    data["cases"] = data["cases"][1:2]
    data["cases"][0]["steps"] = change.get("steps", data["cases"][0]["steps"])
    data["accounts"][1]["opening"] = change.get("card_opening", "0.00")
    path = tmp_path / "cases.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(truth.LedgerError, match=message):
        cards.load_cases(path)


def _card_measurement(expense: str, refused: bool) -> dict[str, Any]:
    figure = {
        "report": truth.INCOME_STATEMENT,
        "line": "expense OTHER_EXPENSE",
        "truth": "0.00",
    }
    return {
        "case": "a",
        "title": "A case",
        "books": "after the steps",
        "steps": [
            {
                "step": "fill bank-may",
                "done": not refused,
                "note": "400: no" if refused else "",
            }
        ],
        "difference_amount": expense,
        "accounts_with_wrong_balance": [],
        "events": {"missed": [], "counted_twice": []},
        "figures": [{**figure, "product": expense}],
    }


def test_the_card_table_states_each_measurement_and_its_change_against_main() -> None:
    page = "\n".join(
        book.render_cards(
            {"cards": [_card_measurement("185.00", False)]},
            {"cards": [_card_measurement("0.00", True)]},
        )
    )

    assert (
        "| A case | after the steps | 185.00 (+185.00) | 185.00 (+185.00) | 0 (0) | 0 (0) | 0 (-1) |"
        in page
    )
    assert "expense OTHER_EXPENSE" in page
    alone = "\n".join(
        book.render_cards({"cards": [_card_measurement("0.00", True)]}, None)
    )
    assert "| A case | after the steps | 0.00 | 0.00 | 0 | 0 | 1 |" in alone
    assert "- fill bank-may: 400: no" in alone


def test_a_change_to_the_card_cases_ends_the_comparison() -> None:
    assert {cards.CASES_PATH, Path(cards.__file__)} <= set(book.HARNESS)


def test_the_stubbed_model_of_the_card_cases_answers_each_cases_rows_and_no_others() -> (
    None
):
    first, second = (
        CASES[name].ledger
        for name in ("refund-is-not-the-payment", "card-statement-deleted")
    )
    stub = ModelStub(first)
    stub.learn(second, "b/")
    url = stub.start()
    try:
        with httpx.Client(base_url=url, trust_env=False) as client:
            for ledger in (first, second):
                body = {
                    "messages": [
                        {
                            "role": "user",
                            "content": _prompt(list(ledger.statements), ledger),
                        }
                    ]
                }
                assert client.post("/chat/completions", json=body).status_code == 200
    finally:
        stub.stop()

    counts = stub.check([f"b/{s.id}" for s in second.statements])

    # The bank's payment gets no category, so that the user has to say what it is.
    assert counts["left without an answer by design"] == 1


def _card_product(answers: dict[str, httpx.Response]) -> httpx.MockTransport:
    """A product that takes every step, except where ``answers`` says otherwise by a path's end."""
    approved: list[bool] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for end, response in answers.items():
            if path.endswith(end):
                return response
        if path == "/accounts":
            return httpx.Response(201, json={"id": json.loads(request.content)["name"]})
        if path == "/statements" and request.method == "POST":
            return httpx.Response(202, json={"id": "s1"})
        if path == "/statements" or path.endswith("/runs"):
            return httpx.Response(200, json={"items": [], "total": 0})
        if path.endswith("/review"):
            return httpx.Response(200, json={"account_id": None, "currency": "SGD"})
        if path.endswith("/conflicts"):
            return httpx.Response(
                200, json={"other_statement_matches": [], "resolved": False}
            )
        if path.endswith("/approvals"):
            approved.append(True)
        status = "approved" if approved else "parsed"
        return httpx.Response(200, json={"status": status, "transactions": []})

    return httpx.MockTransport(answer)


def _take_rejected_bank(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, httpx.Response]
) -> cards.Measurement:
    steps = (
        ("upload", "bank-may"),
        ("reject", "bank-may"),
        ("approve", "bank-may"),
        ("measure", "after"),
    )
    case = dataclasses.replace(CASES["bank-statement-rejected-in-review"], steps=steps)
    monkeypatch.setattr(_Household, "read", lambda self: None)
    transport = _card_product(answers)
    with httpx.Client(base_url="http://product", transport=transport) as client:
        (measured,) = cards._CaseUser(client, case).take()
    return measured


@pytest.mark.parametrize("approval", [200, 500])
def test_a_statement_approved_after_a_rejection_is_in_the_truth_again(
    monkeypatch: pytest.MonkeyPatch, approval: int
) -> None:
    """Also when the approval fails: the books then lack its rows, a difference and not a zero."""
    failed = {"/approvals": httpx.Response(500, text="Internal Server Error")}

    measured = _take_rejected_bank(monkeypatch, failed if approval == 500 else {})

    assert [step.done for step in measured.steps] == [True, True, approval == 200]
    assert {row.account for row in measured.ledger.rows} >= {"dbs_savings"}


def test_an_answer_a_step_can_not_go_on_from_refuses_that_step_and_not_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = {"/review": httpx.Response(500, text="Internal Server Error")}

    measured = _take_rejected_bank(monkeypatch, broken)

    assert [step.done for step in measured.steps] == [True, True, False]
    assert "answered 500" in measured.steps[-1].note
