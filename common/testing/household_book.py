"""Measure the merged reports of one household's statements against its truth ledger.

Usage (from the repository root, with Postgres and an S3 store running)::

    apps/backend/.venv/bin/python -m common.testing.household_book \\
        --json household_report.json --markdown household_report.md [--previous MAIN.json]

``DATABASE_URL`` and ``S3_ENDPOINT`` name the services. The run renders every statement of
``data/household_book/ledger.yaml`` as the household gets it (a PDF, or a CSV export), uploads
them all to one user over the HTTP API, approves them as the review page does (a broker's
positions are imported as its page button does), and compares the merged balance sheets, income
statement, cash flow and per-account balances with the ledger. It does so on two paths (keeping
every choice the page starts with, and with accounts made by hand), each in the declared and in
a shuffled upload order. On the declared order the user then takes the ledger's ``actions``
and the books are compared again.

The CSV path keeps main's own inputs (``data/household_book/ledger_csv.yaml``) and states its
change against main even when the harness has changed, as long as the files and the truth are
the same.

Short sequences around one card repayment (``household_cards.py``) each get a user of their own,
and their books are compared with the truth after the steps.

The three books (the household, its CSV path and the second book) and the card cases are measured
at the same time, each with a backend, database and model stub of its own.

A second book is measured the same way: months of the public transactions of Hack Club, fetched
once at a pinned commit and checksum (``household_public.py``).

The model is a stub that answers from the ledger, so the figures say what the product does with an
ideal reading. The server runs under coverage and the report states which of its functions ran.

A report only: a difference from the truth never fails the command. It fails when there is no
measurement: the run can not execute, the public ledger can not be fetched or is not the pinned one, a declared statement is not uploaded, the model stub fails
or leaves a row or a page unanswered, or the books hold nothing to compare.
"""

from __future__ import annotations

import argparse
import hashlib
import random
import re
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from common.testing import (
    board_io,
    household_cards,
    household_client,
    household_coverage,
    household_pdf,
    household_public,
    household_stub,
)
from common.testing import household_ledger as truth
from common.testing.household_client import BACKEND, Books, RunFailed, keep_books, running_backend
from common.testing.household_stub import ModelStub

SCHEMA_VERSION = 1
DECLARED, SHUFFLED = "declared order", "shuffled order"
# The first path is the headline: it changes nothing that the review page selects by itself.
DEFAULT_PATH, BY_HAND = "default path", "accounts by hand"
PATHS = {DEFAULT_PATH: False, BY_HAND: True}
# The seed of the other upload order. With it, every account of several statements gets them out of order.
SEED = 9
# main's own inputs, byte for byte: CSV exports that carry no account number. The path that shows
# a change to how accounts are told apart or how overlapping statements are treated. Its ledger and
# its upload-order seed stay as they were, so that its figures compare with main's.
CSV_LEDGER = truth.LEDGER_PATH.with_name("ledger_csv.yaml")
CSV_SEED = 7
# How far the date of a booked line may be from the statement row it books.
DATE_TOLERANCE_DAYS = 5
OPENING_MEMO = "Opening balance (statement import)"
#: The event type of an entry that undoes the entry of a row that another statement lists too.
TAKEN_BACK_EVENT = "repeated_statement_row"
GAP_MEMO = "Unexplained statement gap adjustment"
PROCESSING = "Processing"
STUBBED = (
    "the model is ideal: a PDF page is answered with what the ledger says that page prints and a row with "
    "the ledger's category at confidence 95, so a real model's reading errors are not in these numbers; "
    "rows the ledger marks unanswered get no category, and a run that leaves any other row unread or "
    "unanswered fails",
    "exchange rates: the ledger's constant rate is written to fx_rates for every day",
    "no market data is fetched",
)
ZERO = Decimal("0")
# The code that renders, drives, answers for the model and scores. A change to it can move a number.
HARNESS = (
    Path(truth.__file__),
    Path(household_client.__file__),
    Path(__file__),
    Path(household_stub.__file__),
    Path(household_pdf.__file__),
    Path(household_coverage.__file__),
    Path(household_public.__file__),
    Path(household_cards.__file__),
    CSV_LEDGER,
    household_cards.CASES_PATH,
    household_pdf.BASE_GENERATOR,
    *sorted(household_pdf.TEMPLATES.glob("household_*.yaml")),
)


# --- What the books say --------------------------------------------------------------------------


_OWN_NAMES = {"REFUND": "Refunds", "OTHER_INCOME": "Other", "OTHER_EXPENSE": "Other"}


def _account_names(prefix: str, categories: frozenset[str]) -> dict[str, str]:
    side = prefix.title()
    return {f"{side} - {_OWN_NAMES.get(c, c.title())}": f"{prefix} {c}" for c in categories}


# The names the product books categories under, and what Auto-Fill calls a row without one.
LINE_NAMES = {
    "income": _account_names("income", truth.INCOME_CATEGORIES) | {"General Income": "income OTHER_INCOME"},
    "expense": _account_names("expense", truth.EXPENSE_CATEGORIES) | {"General Expense": "expense OTHER_EXPENSE"},
}


def income_statement_line(prefix: str, account_name: str) -> str:
    """The line of the truth that one income or expense account of the product stands for."""
    # The product appends the currency to the name of an account it makes for one currency.
    name = re.sub(r" \([A-Z]{3}\)$", "", account_name)
    return LINE_NAMES[prefix].get(name, f"{prefix} other: {name}")


def other_categories(ledger: truth.Ledger, books: Books) -> list[str]:
    """The booked rows whose other side is not what the ledger's category says.

    A row that no reader can name is left out: nothing says which category it should get.
    """
    entries = [e for e in _live_entries(books) if not _is_plug(e)]
    wrong: list[str] = []
    for accounts, ids in account_groups(ledger, books):
        keys = {account.key for account in accounts}
        name = " + ".join(account.name for account in accounts)
        booked: list[tuple[date, Decimal, str]] = []
        for entry in entries:
            for index, line in enumerate(entry["lines"]):
                if line["account_id"] not in ids:
                    continue
                amount = Decimal(line["amount"]) if line["direction"] == "DEBIT" else -Decimal(line["amount"])
                others = [books.accounts[o["account_id"]] for i, o in enumerate(entry["lines"]) if i != index]
                found = "a move"
                for other in others:
                    kind = str(other["type"]).upper()
                    if kind in ("INCOME", "EXPENSE"):
                        side = kind.lower()
                        found = income_statement_line(side, other["name"]).removeprefix(f"{side} ")
                booked.append((date.fromisoformat(entry["entry_date"]), amount, found))
        rows = sorted((r for r in ledger.rows if r.account in keys), key=lambda r: (r.day, r.amount))
        for row in rows:
            near = [b for b in booked if b[1] == row.amount and abs((b[0] - row.day).days) <= DATE_TOLERANCE_DAYS]
            if not near:
                continue
            expected = "a move" if row.category in truth.MOVE_CATEGORIES else row.category
            # Of the lines that can be this row, the one that agrees, then the nearest in date.
            best = min(near, key=lambda b: (b[2] != expected, abs((b[0] - row.day).days)))
            booked.remove(best)
            if best[2] != expected and not row.unanswered:
                wrong.append(f"{name} {row.day.isoformat()} {row.amount:+.2f}: {expected} booked as {best[2]}")
    return wrong


def product_lines(ledger: truth.Ledger, books: Books) -> truth.Figures:
    """The leaf figures of the product's reports, named as the truth names them."""
    figures: truth.Figures = {}

    def add(report: str, line: str, value: Decimal) -> None:
        figures[report, line] = figures.get((report, line), ZERO) + value

    for day, sheet in books.balance_sheets.items():
        report = truth.balance_sheet_key(day)
        for side in ("assets", "liabilities"):
            for line in sheet[side]:
                value = Decimal(line["amount"])
                keys = sorted(books.held.get(line["account_id"], ()))
                if keys:
                    account = ledger.accounts[keys[0]]
                    expected_side = "liabilities" if account.card else "assets"
                    add(report, account.name, value if side == expected_side else -value)
                elif line["name"] == PROCESSING:
                    add(report, truth.IN_TRANSIT, value if side == "assets" else -value)
                else:
                    add(report, f"other {side}: {line['name']}", value)

    for side, prefix in (("income", "income"), ("expenses", "expense")):
        for line in books.income_statement[side]:
            add(truth.INCOME_STATEMENT, income_statement_line(prefix, line["name"]), Decimal(line["amount"]))

    for name, key in (("beginning cash", "beginning_cash"), ("ending cash", "ending_cash")):
        add(truth.CASH_FLOW, name, Decimal(books.cash_flow["summary"][key]))
    return figures


def product_totals(ledger: truth.Ledger, books: Books) -> truth.Figures:
    """The totals the product itself states."""
    out: truth.Figures = {}
    for day, sheet in books.balance_sheets.items():
        report = truth.balance_sheet_key(day)
        assets, liabilities = Decimal(sheet["total_assets"]), Decimal(sheet["total_liabilities"])
        out[report, "total assets"] = assets
        out[report, "total liabilities"] = liabilities
        out[report, "net worth"] = assets - liabilities
    statement = books.income_statement
    out[truth.INCOME_STATEMENT, "total income"] = Decimal(statement["total_income"])
    out[truth.INCOME_STATEMENT, "total expenses"] = Decimal(statement["total_expenses"])
    out[truth.INCOME_STATEMENT, "net income"] = Decimal(statement["net_income"])
    summary = books.cash_flow["summary"]
    out[truth.CASH_FLOW, "net change in cash"] = Decimal(summary["ending_cash"]) - Decimal(summary["beginning_cash"])
    return out


def _net(*entries: dict[str, Any]) -> set[Decimal]:
    """What the entries leave on their accounts."""
    left: Counter[tuple[str, str]] = Counter()
    for entry in entries:
        for line in entry["lines"]:
            sign = 1 if line["direction"] == "DEBIT" else -1
            left[line["account_id"], line["currency"]] += sign * Decimal(line["amount"])
    return set(left.values())


def _live_entries(books: Books) -> list[dict[str, Any]]:
    """The entries that count: posted, neither voided nor taken back, and not the entry that undoes such a one."""
    reversals = {e.get("void_reversal_entry_id") for e in books.entries if e.get("void_reversal_entry_id")}
    live = {
        e["id"]: e for e in books.entries if e["status"] in ("posted", "reconciled") and e["id"] not in reversals
    }
    for undoing in list(live.values()):
        line = undoing["lines"][0]
        if line.get("event_type") != TAKEN_BACK_EVENT:
            continue
        undone = live.get(line["tags"]["settled_entry_id"])
        # One that leaves money behind counts, so that the comparison shows it.
        if undone is not None and _net(undoing, undone) == {ZERO}:
            del live[undoing["id"]], live[undone["id"]]
    return list(live.values())


def _is_plug(entry: dict[str, Any]) -> bool:
    return entry["memo"] == OPENING_MEMO or entry["memo"].startswith(GAP_MEMO)


def match_rows(
    expected: Sequence[tuple[date, Decimal]], booked: Sequence[tuple[date, Decimal]]
) -> tuple[list[tuple[date, Decimal]], list[tuple[date, Decimal]], list[tuple[date, Decimal]]]:
    """(rows never booked, lines that book a row again, lines no row explains) of one account.

    Each line books at most one row: first a row of the same date and amount, then the nearest
    row of the same amount within the date tolerance.
    """
    open_rows = list(expected)
    spare: list[tuple[date, Decimal]] = []
    for line in booked:
        if line in open_rows:
            open_rows.remove(line)
        else:
            spare.append(line)
    extra: list[tuple[date, Decimal]] = []
    for day, amount in spare:
        near = [r for r in open_rows if r[1] == amount and abs((r[0] - day).days) <= DATE_TOLERANCE_DAYS]
        if near:
            open_rows.remove(min(near, key=lambda r: abs((r[0] - day).days)))
        else:
            extra.append((day, amount))
    again = [
        (day, amount)
        for day, amount in extra
        if any(a == amount and abs((d - day).days) <= DATE_TOLERANCE_DAYS for d, a in expected)
    ]
    unexplained = [line for line in extra if line not in again]
    return open_rows, again, unexplained


def account_groups(ledger: truth.Ledger, books: Books) -> list[tuple[list[truth.Account], set[str]]]:
    """The household accounts that share accounts of the product, with the ids of those."""
    groups: list[tuple[set[str], set[str]]] = [({key}, set()) for key in ledger.accounts]
    for product_id, held in books.held.items():
        touched = [group for group in groups if group[0] & held]
        merged = (set(held).union(*(g[0] for g in touched)), {product_id}.union(*(g[1] for g in touched)))
        groups = [group for group in groups if group not in touched] + [merged]
    order = list(ledger.accounts)
    return [
        ([ledger.accounts[key] for key in sorted(keys, key=order.index)], ids)
        for keys, ids in sorted(groups, key=lambda group: min(order.index(key) for key in group[0]))
    ]


def event_counts(ledger: truth.Ledger, books: Books) -> dict[str, Any]:
    """Whether each row of the household is booked exactly once, and as what."""
    entries = [e for e in _live_entries(books) if not _is_plug(e)]
    missed: list[str] = []
    again: list[str] = []
    unexplained: list[str] = []
    for accounts, ids in account_groups(ledger, books):
        keys = {account.key for account in accounts}
        name = " + ".join(account.name for account in accounts)
        booked = [
            (
                date.fromisoformat(entry["entry_date"]),
                Decimal(line["amount"]) if line["direction"] == "DEBIT" else -Decimal(line["amount"]),
            )
            for entry in entries
            for line in entry["lines"]
            if line["account_id"] in ids
        ]
        expected = [(r.day, r.amount) for r in ledger.rows if r.account in keys]
        for bucket, found in zip((missed, again, unexplained), match_rows(expected, sorted(booked)), strict=True):
            bucket += [f"{name} {day.isoformat()} {amount:+.2f}" for day, amount in found]

    booked_as: Counter[str] = Counter()
    for entry in entries:
        for line in entry["lines"]:
            kind = str(books.accounts[line["account_id"]]["type"]).upper()
            if kind == "INCOME" and line["direction"] == "CREDIT":
                booked_as["income"] += 1
            elif kind == "EXPENSE" and line["direction"] == "DEBIT":
                booked_as["expense"] += 1
    return {
        "rows_expected": len(ledger.rows),
        "missed": missed,
        "counted_twice": again,
        "booked_without_a_row": unexplained,
        "other_category": other_categories(ledger, books),
        "income_events": [sum(r.category in truth.INCOME_CATEGORIES for r in ledger.rows), booked_as["income"]],
        "expense_events": [sum(r.category in truth.EXPENSE_CATEGORIES for r in ledger.rows), booked_as["expense"]],
    }


def unexplained_amounts(ledger: truth.Ledger, books: Books, lines: truth.Figures) -> dict[str, Decimal]:
    """Money the books hold without an event of the household behind it, in the base currency."""
    gaps = ZERO
    for entry in _live_entries(books):
        if entry["memo"].startswith(GAP_MEMO):
            line = entry["lines"][0]
            gaps += ledger.to_base(Decimal(line["amount"]), line["currency"])
    end = truth.balance_sheet_key(ledger.end)
    residual = lines.get((end, truth.IN_TRANSIT), ZERO) - truth.in_transit(ledger, ledger.end)
    bridge = books.cash_flow.get("cash_bridge") or {}
    amounts = {
        "statement gap adjustments": gaps,
        "money in transit beyond the truth": abs(residual),
        "cash flow without a class": abs(Decimal(bridge.get("unclassified_cash") or "0")),
        "cash flow bridge discrepancy": abs(Decimal(bridge.get("discrepancy") or "0")),
    }
    amounts["total"] = sum(amounts.values(), ZERO)
    return amounts


def weighted_difference(expected: truth.Figures, found: truth.Figures) -> tuple[Decimal, Decimal]:
    """(sum of the absolute differences of all leaf figures, that sum as a percentage of the truth)."""
    difference = sum((abs(found.get(k, ZERO) - expected.get(k, ZERO)) for k in expected.keys() | found.keys()), ZERO)
    size = sum((abs(v) for v in expected.values()), ZERO)
    if not size:
        raise RunFailed("the truth ledger states no figure, so nothing can be compared")
    return difference, (difference * 100 / size).quantize(Decimal("0.01"))


def compare(ledger: truth.Ledger, books: Books) -> dict[str, Any]:
    """How far one set of books is from the truth."""
    expected_lines = truth.truth_lines(ledger)
    found_lines = product_lines(ledger, books)
    expected_all = {**expected_lines, **truth.totals(ledger, expected_lines)}
    found_all = {**found_lines, **product_totals(ledger, books)}
    difference, share = weighted_difference(expected_lines, found_lines)

    names = {a.name for a in ledger.accounts.values()}
    wrong = sorted(
        {
            line
            for report, line in expected_lines
            if line in names and found_lines.get((report, line), ZERO) != expected_lines[report, line]
        }
    )
    figures = [
        {
            "report": report,
            "line": line,
            "truth": f"{expected_all.get((report, line), ZERO):.2f}",
            "product": f"{found_all.get((report, line), ZERO):.2f}",
        }
        for report, line in sorted(expected_all.keys() | found_all.keys())
    ]
    return {
        "open_items": {"unmatched rows": books.unmatched_rows, "pending matches": books.pending_matches},
        "figures_compared": len(figures),
        "difference_amount": f"{difference:.2f}",
        "difference_percent": f"{share:.2f}",
        "accounts_with_wrong_balance": wrong,
        "events": event_counts(ledger, books),
        "unexplained": {k: f"{v:.2f}" for k, v in unexplained_amounts(ledger, books, found_lines).items()},
        "figures": figures,
    }


def score(ledger: truth.Ledger, books: Books) -> dict[str, Any]:
    """Every number of one upload order."""
    declared = {s.id for s in ledger.statements}
    uploaded = {s.id for s in books.statements if s.uploaded}
    if uploaded != declared:
        problems = "; ".join(f"{s.id}: {s.problem}" for s in books.statements if not s.uploaded)
        raise RunFailed(f"uploaded {len(uploaded)} of {len(declared)} declared statements. {problems}")
    if not any(s.approved for s in books.statements) or not books.entries:
        raise RunFailed("no statement reached the books, so there is nothing to compare")

    return {
        "upload_order": books.order,
        "statements_declared": len(declared),
        "statements_uploaded": len(uploaded),
        "statements_approved": sum(s.approved for s in books.statements),
        "not_approved": {s.id: s.problem for s in books.statements if not s.approved},
        "user_steps": dict(sorted(books.steps.items())),
        **compare(ledger, books),
    }


def order_difference(first: dict[str, Any], second: dict[str, Any]) -> list[dict[str, str]]:
    """What the upload order changed: every figure and count that differs between the two runs."""

    def values(run: dict[str, Any]) -> dict[str, str]:
        out = {f"{f['report']} / {f['line']}": f["product"] for f in run["figures"]}
        out["statements approved"] = str(run["statements_approved"])
        out["not approved"] = ", ".join(sorted(run["not_approved"])) or "none"
        out["events missed"] = str(len(run["events"]["missed"]))
        out["events counted twice"] = str(len(run["events"]["counted_twice"]))
        out["unexplained amount"] = run["unexplained"]["total"]
        return out

    a, b = values(first), values(second)
    return [
        {"what": key, DECLARED: a.get(key, "0.00"), SHUFFLED: b.get(key, "0.00")}
        for key in sorted(a.keys() | b.keys())
        if a.get(key, "0.00") != b.get(key, "0.00")
    ]


# --- The report ----------------------------------------------------------------------------------

HEADLINES: tuple[tuple[str, Any], ...] = (
    ("amount-weighted difference", lambda r: Decimal(r["difference_amount"])),
    ("difference, % of the truth", lambda r: Decimal(r["difference_percent"])),
    ("unexplained amount", lambda r: Decimal(r["unexplained"]["total"])),
    ("accounts with a wrong balance", lambda r: len(r["accounts_with_wrong_balance"])),
    ("events counted twice", lambda r: len(r["events"]["counted_twice"])),
    ("events missed", lambda r: len(r["events"]["missed"])),
    ("lines booked without a statement row", lambda r: len(r["events"]["booked_without_a_row"])),
    ("rows booked under another category", lambda r: len(r["events"]["other_category"])),
    ("statements not approved", lambda r: len(r["not_approved"])),
)


def _delta(now: Any, before: Any) -> str:
    change = now - before
    return f"+{change}" if change > 0 else str(change)


def _change(read: Any, now: dict[str, Any], before: dict[str, Any]) -> str:
    try:
        earlier = read(before)
    except KeyError:
        return "n/a"  # a measure the earlier report did not state
    return _delta(read(now), earlier)


AFTER_HEADLINES: tuple[tuple[str, Any], ...] = (
    *HEADLINES,
    ("steps the product did not take", lambda r: sum(not s["done"] for s in r["user_steps_taken"])),
    ("rows left for the user", lambda r: r["open_items"]["unmatched rows"]),
)


def _labels(path: str) -> tuple[str, str]:
    """The names of the two runs of one path: the declared and the shuffled upload order."""
    return path, f"{path}, shuffled"


def _numbers(
    report: dict[str, Any],
    previous: dict[str, Any] | None,
    labels: Sequence[str],
    *,
    after: bool = False,
) -> str:
    def run(source: dict[str, Any], label: str) -> dict[str, Any]:
        found = source["runs"][label]
        return found["after"] if after else found

    rows = []
    for name, read in AFTER_HEADLINES if after else HEADLINES:
        row = [name, *[read(run(report, label)) for label in labels]]
        if previous:
            row += [_change(read, run(report, label), run(previous, label)) for label in labels]
        rows.append(row)
    headers = ["measure", *labels]
    if previous:
        headers += [f"delta to main, {label}" for label in labels]
    return board_io.table(headers, rows)


def _run_details(title: str, run: dict[str, Any]) -> list[str]:
    """Every difference of one run, listed."""
    out = [f"### {title}", ""]
    wrong = [f for f in run["figures"] if f["truth"] != f["product"]]
    out.append(f"<details><summary>{len(wrong)} figures differ from the truth</summary>\n")
    out.append(board_io.table(["report", "line", "truth", "product"], [list(f.values()) for f in wrong]))
    out.append("</details>\n")
    for heading, items in (
        ("Counted twice", run["events"]["counted_twice"]),
        ("Missed", run["events"]["missed"]),
        ("Booked without a statement row", run["events"]["booked_without_a_row"]),
        ("Booked under another category", run["events"]["other_category"]),
        ("Not approved", [f"{k}: {v}" for k, v in run["not_approved"].items()]),
    ):
        if items:
            out += [f"{heading}:", "", *[f"- {item}" for item in items], ""]
    out.append(
        "Unexplained: "
        + ", ".join(f"{k} {v}" for k, v in run["unexplained"].items())
        + ". Left for the user: "
        + ", ".join(f"{v} {k}" for k, v in run["open_items"].items())
        + ". Steps the user took: "
        + (", ".join(f"{k} {v}" for k, v in run["user_steps"].items()) or "none")
        + ". Model rows: "
        + ", ".join(f"{k} {v}" for k, v in run["model_rows"].items())
        + ".\n"
    )
    kinds = ("meta", "rows", "checkpoints", "positions")
    answered = {"classify", "account nature"} | {f"extraction {k}" for k in kinds}
    if run["model_calls"].keys() - answered:
        out.append(f"Model calls the stub did not answer: {run['model_calls']}.\n")
    return out


def bank_totals(ledger: truth.Ledger) -> dict[str, str]:
    """The income and expenses that the statements of a book show."""
    totals = truth.totals(ledger, truth.truth_lines(ledger))
    return {name: f"{totals[truth.INCOME_STATEMENT, f'total {name}']:.2f}" for name in ("income", "expenses")}


def render_public(report: dict[str, Any], previous: dict[str, Any] | None) -> list[str]:
    """The section of the second book: real transactions, statements laid out here."""
    public = report["public"]
    runs, shape = public["runs"], public["ledger"]
    before = (previous or {}).get("public")
    out = [
        "## A second book: the public transactions of Hack Club",
        "",
        household_public.ATTRIBUTION + ".",
        "",
        f"{shape['statements']} statements of {shape['accounts']} bank accounts, {shape['period']}, one a month "
        "for each account. Only the transactions are real: dates, amounts, accounts and categories. The statement "
        "layouts and account numbers are generated here, and each distinct payee is printed as a token, so no "
        "person's name is carried. The model is the same ideal stub.",
        "",
        _numbers(public, before, list(PATHS)),
        _numbers(public, before, [_labels(path)[1] for path in PATHS]),
        "Their account on the other side of a row, and the category it has here. A transaction split over "
        "several of their accounts is one statement line and takes the category of its largest part. Money "
        "paid back to or by a person gets no category from the model, as no statement says what it paid for: "
        "Auto-Fill files it, and it is not scored as a category.",
        "",
        board_io.table(["their account", "our category"], [list(pair) for pair in household_public.mapping_table()]),
        "The truth above is what the bank statements show, and the ledger's own books of the same months "
        "differ from it. They hold what people paid from their own pocket on the day of the purchase, where a "
        "statement shows only the money paid back to them. And a deposit that was taken back again is nothing "
        "in the books but money in and money out on a statement.",
        "",
        board_io.table(
            ["of the months", "the ledger's own books", "the bank statements (the truth here)"],
            [
                ["income", public["own"]["income"], public["bank"]["income"]],
                ["expenses", public["own"]["expenses"], public["bank"]["expenses"]],
                ["expenses no bank statement shows", public["own"]["expenses no bank statement shows"], "0.00"],
            ],
        ),
    ]
    for label, run in runs.items():
        out += _run_details(f"Hack Club, {label}", run)
    return out


def _is_category_line(figure: dict[str, str]) -> bool:
    """A line of one category on the income statement, not a total."""
    return figure["report"] == truth.INCOME_STATEMENT and not figure["line"].startswith(("total", "net"))


# What one measurement of a card case shows in the table.
CARD_MEASURES: tuple[tuple[str, Any], ...] = (
    HEADLINES[0],
    (
        "of it, income and expenses",
        lambda r: sum(
            (abs(Decimal(f["product"]) - Decimal(f["truth"])) for f in r["figures"] if _is_category_line(f)),
            Decimal("0.00"),
        ),
    ),
    HEADLINES[3],
    ("rows missed or counted twice", lambda r: len(r["events"]["missed"]) + len(r["events"]["counted_twice"])),
    ("steps refused", lambda r: sum(not s["done"] for s in r["steps"])),
)


def render_cards(report: dict[str, Any], previous: dict[str, Any] | None) -> list[str]:
    """The card cases: one line for each measurement, with the change against main beside each figure."""
    before = {(c["case"], c["books"]): c for c in (previous or {}).get("cards", ())}
    rows = []
    for card in report["cards"]:
        earlier = before.get((card["case"], card["books"]))
        row = [card["title"], card["books"]]
        for _, read in CARD_MEASURES:
            change = f" ({_change(read, card, earlier)})" if earlier else ""
            row.append(f"{read(card)}{change}")
        rows.append(row)
    out = [
        "### Card repayments, step by step",
        "",
        "Each case is a user of its own. A payment whose card the user named is on that card, also while no "
        "statement of the card lists it." + (" In brackets: the change against main." if before else ""),
        "",
        board_io.table(["case", "books", *[name for name, _ in CARD_MEASURES]], rows),
    ]
    for card in report["cards"]:
        wrong = [f for f in card["figures"] if f["truth"] != f["product"]]
        refused = [f"- {s['step']}: {s['note']}" for s in card["steps"] if not s["done"]]
        out.append(f"<details><summary>{card['title']}, {card['books']}: {len(wrong)} figures differ</summary>\n")
        out.append(board_io.table(["report", "line", "truth", "product"], [list(f.values()) for f in wrong]))
        if refused:
            out += ["Steps the product refused:", "", *refused, ""]
        out.append("</details>\n")
    return out


def _expectations(run: dict[str, Any]) -> tuple[Any, ...]:
    """What a run was asked: the statements, their upload order and the figures that are true."""
    stated = {(f["report"], f["line"]): f["truth"] for f in run["figures"] if Decimal(f["truth"])}
    return run.get("upload_order"), run.get("statements_declared"), stated


def earlier_csv_runs(report: dict[str, Any], earlier: dict[str, Any]) -> dict[str, Any] | None:
    """The runs of an earlier report that read the same files and were asked the same, or None.

    A report from before this path existed holds these inputs as its household. The harness is not
    compared: what a run was asked is, and the files too where the earlier report names them.
    """
    found = earlier.get("csv", earlier)
    if found.get("inputs", report["csv"]["inputs"]) != report["csv"]["inputs"]:
        return None
    for label, run in report["csv"]["runs"].items():
        other = found["runs"].get(label)
        if other is None or _expectations(other) != _expectations(run):
            return None
    return found


def render_csv(report: dict[str, Any], earlier: dict[str, Any] | None) -> list[str]:
    """The path that compares with main: the household as main's CSV exports stated it."""
    shape = report["csv"]["ledger"]
    before = earlier_csv_runs(report, earlier) if earlier else None
    out = [
        "### The same household from CSV exports",
        "",
        f"main's own inputs, kept as they were: {shape['statements']} CSV statements of {shape['accounts']} "
        "accounts, none with an account number, and main's ledger and upload order. Nothing in a file says which "
        "account of a bank it is of, so this path shows how the product tells accounts apart and treats "
        "statements that overlap. It has no broker and no steps after the uploads.",
        "",
    ]
    if earlier and before is None:
        out += [
            "no delta: the earlier report measured other statements, another upload order or another truth.",
            "",
        ]
    elif before is not None and earlier.get("measured_with") != report.get("measured_with"):
        out += [
            "The delta is shown although the harness is not the one that made main's report: the statements "
            "and the truth are the same, and a delta can still come from the harness.",
            "",
        ]
    out.append(_numbers(report["csv"], before, list(PATHS)))
    out.append(_numbers(report["csv"], before, [_labels(path)[1] for path in PATHS]))
    return out


def render(
    report: dict[str, Any],
    previous: dict[str, Any] | None,
    note: str,
    *,
    earlier: dict[str, Any] | None = None,
) -> str:
    """The page. ``previous`` is a report of the same instrument; ``earlier`` is main's report whatever made it."""
    runs = report["runs"]
    first = runs[DEFAULT_PATH]
    out = [
        "## One household, one set of books",
        "",
        f"{first['statements_uploaded']} statements of {report['ledger']['accounts']} accounts, "
        f"{report['ledger']['period']}, uploaded to one user; {first['figures_compared']} figures compared. "
        "A report, not a gate. Stubbed: " + "; ".join(report["stubbed"]) + ".",
        "",
        f"**{DEFAULT_PATH}** keeps everything the review page selects by itself; "
        f"**{BY_HAND}** makes one account for each account of the household first.",
        "",
    ]
    if note:
        out += [note + ".", ""]
    out.append(_numbers(report, previous, list(PATHS)))
    if "csv" in report:
        out += render_csv(report, earlier or previous)
    out += ["### After what the user does next", ""]
    out += [
        "The same file again, a statement deleted and uploaded again, one entry voided and one category "
        "corrected, compared with the ledger after those steps.",
        "",
    ]
    out.append(_numbers(report, previous, list(PATHS), after=True))
    for label in PATHS:
        steps = [
            f"- {s['step']}: {'done' if s['done'] else 'NOT done'}{' (' + s['note'] + ')' if s['note'] else ''}"
            for s in runs[label]["after"]["user_steps_taken"]
        ]
        out += [f"{label.capitalize()}:", "", *steps, ""]
    if "cards" in report:
        out += render_cards(report, previous)
    out += [
        "### What the run executed",
        "",
        f"Functions under apps/backend/src that ran at least one line of their own, in {report['seconds']:.0f} s.",
        "",
        household_coverage.table(report["functions"], previous.get("functions") if previous else None),
    ]
    out += ["The same statements in another upload order:", ""]
    out.append(_numbers(report, previous, [_labels(path)[1] for path in PATHS]))

    for label in PATHS:
        events = runs[label]["events"]
        out.append(
            f"{label.capitalize()}: income events booked {events['income_events'][1]} of "
            f"{events['income_events'][0]}, expense events booked {events['expense_events'][1]} of "
            f"{events['expense_events'][0]}.\n"
        )
    totals: dict[tuple[str, str], list[str]] = {}
    for label in PATHS:
        for figure in runs[label]["figures"]:
            if figure["line"] in ("net worth", "total income", "total expenses", "net income"):
                row = totals.setdefault((figure["report"], figure["line"]), [figure["truth"]])
                row.append(figure["product"])
    out.append(board_io.table(["report", "total", "truth", *PATHS], [[*key, *row] for key, row in totals.items()]))

    for label, run in runs.items():
        out += _run_details(label.capitalize(), run)

    out += ["### What the upload order changed", ""]
    for path, difference in report["order_difference"].items():
        out += [f"{path.capitalize()}:", ""]
        if difference:
            out.append(
                board_io.table(
                    ["what", DECLARED, SHUFFLED], [[d["what"], d[DECLARED], d[SHUFFLED]] for d in difference]
                )
            )
        else:
            out.append("Nothing.\n")
    if "csv" in report:
        for label, run in report["csv"]["runs"].items():
            out += _run_details(f"CSV exports, {label}", run)
    if "public" in report:
        out += render_public(report, previous)
    return "\n".join(out) + "\n"


# --- The run -------------------------------------------------------------------------------------


def shuffled(ids: Sequence[str], seed: int) -> list[str]:
    order = list(ids)
    random.Random(seed).shuffle(order)
    if order == list(ids):
        raise RunFailed(f"seed {seed} leaves the upload order as declared")
    return order


def measure(ledger: truth.Ledger, seed: int) -> dict[str, Any]:
    started = time.monotonic()
    public = household_public.load()
    with tempfile.TemporaryDirectory() as scratch:
        coverage_run = household_coverage.Measure(BACKEND / "src", Path(scratch))
        exports = truth.load_ledger(CSV_LEDGER)
        books = ((ledger, seed, True), (exports, CSV_SEED, False), (public.ledger, seed, False))
        # At the same time, each with a backend, database and model stub of its own: nothing is shared
        # that could move a figure, and the step takes about as long as its longest book.
        with ThreadPoolExecutor(len(books) + 1) as pool:
            running = [pool.submit(_measure_books, b, s, coverage_run, actions=a) for b, s, a in books]
            cards = pool.submit(_measure_cards, household_cards.load_cases(), coverage_run)
            report, third, second = [future.result() for future in running]
        report["cards"] = cards.result()
        files = hashlib.sha256()
        for statement in exports.statements:
            files.update(truth.render_statement(exports, statement))
        report["csv"] = {"ledger": third["ledger"], "runs": third["runs"], "inputs": files.hexdigest()}
        report["public"] = {
            "ledger": second["ledger"],
            "runs": second["runs"],
            "own": {name: f"{value:.2f}" for name, value in public.own.items()},
            "bank": bank_totals(public.ledger),
        }
        try:
            report["functions"] = coverage_run.shares()
        except RuntimeError as exc:
            raise RunFailed(str(exc)) from exc
    report["seconds"] = round(time.monotonic() - started, 1)
    return report


def _measure_cards(
    cases: Sequence[household_cards.Case], coverage_run: household_coverage.Measure
) -> list[dict[str, Any]]:
    """Every card case on one backend and stub, each with a user of its own."""
    stub = ModelStub(cases[0].ledger)
    for case in cases:
        stub.learn(case.ledger, f"{case.id}/")
    model_url = stub.start()
    measured: list[dict[str, Any]] = []
    # As for the other books, the stub answers for the statements the product accepted.
    accepted: set[str] = set()
    try:
        with running_backend(cases[0].ledger, model_url, coverage_run) as url:
            for case in cases:
                for found in household_cards.take_case(url, case):
                    accepted.update(
                        f"{case.id}/{s.step.split()[1]}" for s in found.steps if s.done and s.step.startswith("upload ")
                    )
                    if not found.books.entries:
                        raise RunFailed(f"{case.id}: nothing reached the books, so there is nothing to compare")
                    measured.append(
                        {
                            "case": case.id,
                            "title": case.title,
                            "books": found.label,
                            "steps": [asdict(step) for step in found.steps],
                            **compare(found.ledger, found.books),
                        }
                    )
        stub.check(sorted(accepted))
    finally:
        stub.stop()
    return measured


def _measure_books(
    ledger: truth.Ledger, seed: int, coverage_run: household_coverage.Measure, *, actions: bool
) -> dict[str, Any]:
    """Every path and upload order of one book, on a backend and a stub of its own."""
    declared = [s.id for s in ledger.statements]
    runs: dict[str, Any] = {}
    stub = ModelStub(ledger)
    model_url = stub.start()
    try:
        with running_backend(ledger, model_url, coverage_run) as url:
            for path, by_hand in PATHS.items():
                for label, order in zip(_labels(path), (declared, shuffled(declared, seed)), strict=True):
                    stub.begin()
                    before = Counter(stub.calls)
                    user = {
                        "email": f"household-{uuid.uuid4().hex}@example.com",
                        "password": "Password123!",
                        "name": "Household",
                    }
                    # The user takes the ledger's steps once on each path, after the declared order.
                    books = keep_books(url, ledger, order, user, by_hand=by_hand, actions=actions and label == path)
                    calls = stub.calls - before
                    try:
                        model_rows = stub.check([s.id for s in books.statements if s.parsed])
                    except RunFailed as exc:
                        raise RunFailed(f"{label}: {exc}") from exc
                    runs[label] = {
                        **score(ledger, books),
                        "model_calls": dict(sorted(calls.items())),
                        "model_rows": model_rows,
                    }
                    if books.after:
                        runs[label]["after"] = {
                            **score(truth.after_actions(ledger), books.after),
                            "user_steps_taken": [asdict(step) for step in books.after.user_steps_taken],
                        }
    finally:
        stub.stop()
    return {
        "schema_version": SCHEMA_VERSION,
        "ledger": {
            "accounts": len(ledger.accounts),
            "statements": len(ledger.statements),
            "rows": len(ledger.rows),
            "period": f"{ledger.start.isoformat()} to {ledger.end.isoformat()}",
        },
        "stubbed": list(STUBBED),
        "shuffle_seed": seed,
        "runs": runs,
        "order_difference": {path: order_difference(*[runs[label] for label in _labels(path)]) for path in PATHS},
    }


def measurement_digest(ledger_path: Path, harness: Sequence[Path] = HARNESS) -> str:
    """Names what measured: two reports compare only when the ledger, harness and stub are the same."""
    digest = hashlib.sha256()
    for path in (ledger_path, *harness):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    board_io.add_report_arguments(parser)
    parser.add_argument("--ledger", type=Path, default=truth.LEDGER_PATH)
    parser.add_argument("--seed", type=int, default=SEED, help="seed of the shuffled upload order")
    args = parser.parse_args(argv)
    previous, note = board_io.load_previous(args.previous, SCHEMA_VERSION)
    try:
        report = measure(truth.load_ledger(args.ledger), args.seed)
    except (RunFailed, truth.LedgerError) as exc:
        print(f"household book: no measurement: {exc}", file=sys.stderr)
        return 1
    report["measured_with"] = measurement_digest(args.ledger)
    earlier = previous
    if previous and previous.get("measured_with") != report["measured_with"]:
        previous, note = None, "no comparable baseline: the earlier report used another ledger, harness or stub"
    board_io.emit(report, render(report, previous, note, earlier=earlier), args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
