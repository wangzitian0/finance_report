"""The truth of the one-household measurement: the ledger, its statement files and its figures.

Standard library and PyYAML only, and nothing of the product: the expected figures are the
arithmetic of ``data/household_book/ledger.yaml``, never an answer of the system under test.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import yaml

LEDGER_PATH = Path(__file__).parent / "data" / "household_book" / "ledger.yaml"

INCOME_CATEGORIES = frozenset({"SALARY", "INTEREST", "REFUND", "OTHER_INCOME"})
EXPENSE_CATEGORIES = frozenset(
    {
        "HOUSING",
        "GROCERIES",
        "DINING",
        "SHOPPING",
        "UTILITIES",
        "ENTERTAINMENT",
        "TRANSPORT",
        "TRAVEL",
        "INSURANCE",
        "FEES",
        "OTHER_EXPENSE",
    }
)
# Money that moves between places the household owns: neither income nor expense.
MOVE_CATEGORIES = frozenset({"TRANSFER", "CARD_REPAYMENT"})

IN_TRANSIT = "money in transit"
# How the household gets a statement of an account: the monthly PDF, or a CSV export.
PDF, CSV = "pdf", "csv"
# What the user does after every statement is in.
UPLOAD_AGAIN, REPLACE_STATEMENT, VOID_ENTRY, CORRECT_CATEGORY = (
    "upload_again",
    "delete_and_upload_again",
    "void_entry",
    "correct_category",
)
CENT = Decimal("0.01")


class LedgerError(ValueError):
    """The ledger file states something that cannot be a household's books."""


@dataclass(frozen=True, slots=True)
class Account:
    key: str
    name: str
    institution: str
    currency: str
    opening: Decimal
    card: bool
    # The account number that the PDF statements print.
    number: str = ""
    # A broker's account: its statements list holdings, and it is worth what the latest one says.
    brokerage: bool = False


@dataclass(frozen=True, slots=True)
class Row:
    event: str
    category: str
    account: str
    day: date
    amount: Decimal
    text: str
    unanswered: bool = False


@dataclass(frozen=True, slots=True)
class Position:
    """One holding as a broker's statement lists it at the end of its period."""

    symbol: str
    quantity: Decimal
    price: Decimal
    market_value: Decimal
    cost_basis: Decimal


@dataclass(frozen=True, slots=True)
class Statement:
    id: str
    account: str
    start: date
    end: date
    holder: str
    reworded: Mapping[str, str]
    format: str = CSV
    positions: tuple[Position, ...] = ()

    @property
    def filename(self) -> str:
        return f"{self.id}.{self.format}"


@dataclass(frozen=True, slots=True)
class Action:
    """One thing the user does once the statements are in."""

    kind: str
    statement: str = ""
    event: str = ""
    category: str = ""


@dataclass(frozen=True, slots=True)
class Ledger:
    start: date
    end: date
    base_currency: str
    rates: Mapping[str, Decimal]
    accounts: Mapping[str, Account]
    rows: tuple[Row, ...]
    external: Mapping[str, str]
    statements: tuple[Statement, ...]
    actions: tuple[Action, ...] = ()

    def to_base(self, amount: Decimal, currency: str) -> Decimal:
        if currency == self.base_currency:
            return amount
        return (amount * self.rates[currency]).quantize(CENT, ROUND_HALF_UP)

    def base_amount(self, row: Row) -> Decimal:
        return self.to_base(row.amount, self.accounts[row.account].currency)

    def balance(self, account: str, on: date) -> Decimal:
        """The balance of one account, in its currency, after every row dated ``on`` or earlier.

        A broker's account has no rows: it is worth what its latest statement up to ``on`` lists.
        """
        if self.accounts[account].brokerage:
            listed = [s for s in self.statements if s.account == account and s.end <= on]
            latest = max(listed, key=lambda s: s.end, default=None)
            return sum((p.market_value for p in latest.positions), Decimal("0")) if latest else Decimal("0")
        moved = sum((r.amount for r in self.rows if r.account == account and r.day <= on), Decimal("0"))
        return self.accounts[account].opening + moved

    def listed(self, statement: Statement) -> list[tuple[Row, str]]:
        """The rows one statement prints, each with the description that statement gives it."""
        rows = [r for r in self.rows if r.account == statement.account and statement.start <= r.day <= statement.end]
        return [(r, statement.reworded.get(r.event, r.text)) for r in sorted(rows, key=lambda r: r.day)]

    def checkpoints(self) -> list[date]:
        """Every month end of the period."""
        ends, day = [], self.start
        while day <= self.end:
            if (day + timedelta(days=1)).month != day.month or day == self.end:
                ends.append(day)
            day += timedelta(days=1)
        return ends


def _money(value: Any, where: str) -> Decimal:
    if not isinstance(value, str):
        raise LedgerError(f"{where}: an amount is a quoted string, not {type(value).__name__}")
    amount = Decimal(value)
    if amount != amount.quantize(CENT):
        raise LedgerError(f"{where}: {value} has more than two decimal places")
    return amount.quantize(CENT)


def _position(item: Mapping[str, Any], where: str) -> Position:
    quantity = Decimal(str(item["quantity"]))
    price, market_value = _money(item["price"], where), _money(item["market_value"], where)
    if quantity * price != market_value:
        raise LedgerError(f"{where}: {item['symbol']} is not worth its quantity times price")
    return Position(item["symbol"], quantity, price, market_value, _money(item["cost_basis"], where))


def load_ledger(path: Path = LEDGER_PATH) -> Ledger:
    return parse_ledger(yaml.safe_load(path.read_text(encoding="utf-8")))


def parse_ledger(data: Mapping[str, Any]) -> Ledger:
    accounts: dict[str, Account] = {}
    for item in data["accounts"]:
        accounts[item["key"]] = Account(
            key=item["key"],
            name=item["name"],
            institution=item["institution"],
            currency=item["currency"],
            opening=_money(item["opening"], item["key"]),
            card=bool(item.get("card", False)),
            number=str(item.get("number", "")),
            brokerage=bool(item.get("brokerage", False)),
        )
    externals = {item["key"] for item in data.get("external_accounts", [])}
    rows: list[Row] = []
    external: dict[str, str] = {}
    events: set[str] = set()
    for event in data["events"]:
        name, category = event["id"], event["category"]
        if name in events:
            raise LedgerError(f"two events are called {name}")
        events.add(name)
        if category not in INCOME_CATEGORIES | EXPENSE_CATEGORIES | MOVE_CATEGORIES:
            raise LedgerError(f"{name}: unknown category {category}")
        own = [
            Row(
                event=name,
                category=category,
                account=row["account"],
                day=row["date"],
                amount=_money(row["amount"], name),
                text=row["text"],
                # One side of a move can be the one that no reader names.
                unanswered=bool(row.get("unanswered", event.get("unanswered", False))),
            )
            for row in event["rows"]
        ]
        if "external" in event:
            if event["external"] not in externals:
                raise LedgerError(f"{name}: {event['external']} is not a declared external account")
            external[name] = event["external"]
        rows.extend(own)

    exports = {item["key"]: item.get("export", CSV) for item in data["accounts"]}
    statements = tuple(
        Statement(
            id=item["id"],
            account=item["account"],
            start=item["from"],
            end=item["to"],
            holder=item["holder"],
            reworded=dict(item.get("reworded", {})),
            format=item.get("format") or exports.get(item["account"], CSV),
            positions=tuple(_position(entry, item["id"]) for entry in item.get("positions", [])),
        )
        for item in data["statements"]
    )
    period = data["period"]
    ledger = Ledger(
        start=period["start"],
        end=period["end"],
        base_currency=data["base_currency"],
        rates={code: _money(rate, f"rate {code}") for code, rate in data.get("rates", {}).items()},
        accounts=accounts,
        rows=tuple(rows),
        external=external,
        statements=statements,
        actions=tuple(
            Action(
                kind=item["do"],
                statement=item.get("statement", ""),
                event=item.get("event", ""),
                category=item.get("category", ""),
            )
            for item in data.get("actions", [])
        ),
    )
    check(ledger)
    return ledger


def check(ledger: Ledger) -> None:
    """Refuse books that no household could have."""
    for row in ledger.rows:
        if row.account not in ledger.accounts:
            raise LedgerError(f"{row.event}: unknown account {row.account}")
        if ledger.accounts[row.account].brokerage:
            raise LedgerError(f"{row.event}: the broker's account has no rows")
        if not ledger.start <= row.day <= ledger.end:
            raise LedgerError(f"{row.event}: {row.day} is outside the period")
        if row.category in INCOME_CATEGORIES and row.amount <= 0:
            raise LedgerError(f"{row.event}: income is money in")
        if row.category in EXPENSE_CATEGORIES and row.amount >= 0:
            raise LedgerError(f"{row.event}: an expense is money out")

    for event in {row.event for row in ledger.rows}:
        legs = [r for r in ledger.rows if r.event == event]
        if legs[0].category not in MOVE_CATEGORIES:
            if len(legs) != 1:
                raise LedgerError(f"{event}: income and expense have one row")
        elif event in ledger.external:
            if len(legs) != 1:
                raise LedgerError(f"{event}: money to an external account has one row")
        elif len(legs) != 2 or sum(ledger.base_amount(r) for r in legs) != 0:
            raise LedgerError(f"{event}: a move has two rows that add up to nothing")

    ids = [s.id for s in ledger.statements]
    if len(ids) != len(set(ids)):
        raise LedgerError("two statements have one id")
    listed: set[Row] = set()
    for statement in ledger.statements:
        account = ledger.accounts[statement.account]
        if bool(statement.positions) != account.brokerage:
            raise LedgerError(f"{statement.id}: a broker's statement, and no other, lists its holdings")
        if account.brokerage and statement.format != PDF:
            raise LedgerError(f"{statement.id}: a broker's statement is a {PDF} file")
        printed = [row for row, _ in ledger.listed(statement)]
        if not printed and not account.brokerage:
            raise LedgerError(f"{statement.id} lists no row")
        unknown = set(statement.reworded) - {row.event for row in printed}
        if unknown:
            raise LedgerError(f"{statement.id} rewords {sorted(unknown)}, which it does not list")
        listed.update(printed)
    missing = [row.event for row in ledger.rows if row not in listed]
    if missing:
        raise LedgerError(f"no statement lists {missing}")

    for statement in ledger.statements:
        if statement.format not in (PDF, CSV):
            raise LedgerError(f"{statement.id}: a statement is a {PDF} or a {CSV} file, not {statement.format}")
        if statement.format == PDF and not ledger.accounts[statement.account].number:
            raise LedgerError(f"{statement.id}: a PDF statement prints an account number")
    _check_actions(ledger)


def _check_actions(ledger: Ledger) -> None:
    events = {row.event: row for row in ledger.rows}
    for action in ledger.actions:
        if action.kind in (UPLOAD_AGAIN, REPLACE_STATEMENT):
            if action.statement not in {s.id for s in ledger.statements}:
                raise LedgerError(f"{action.kind}: {action.statement!r} is not a statement")
        elif action.kind in (VOID_ENTRY, CORRECT_CATEGORY):
            row = events.get(action.event)
            if row is None:
                raise LedgerError(f"{action.kind}: {action.event!r} is not an event")
            if row.category in MOVE_CATEGORIES:
                raise LedgerError(f"{action.event}: the user voids or corrects income and expenses only")
            if action.kind == CORRECT_CATEGORY:
                side = INCOME_CATEGORIES if row.amount > 0 else EXPENSE_CATEGORIES
                if action.category not in side or action.category == row.category:
                    raise LedgerError(f"{action.event}: {action.category!r} is not another category of that side")
        else:
            raise LedgerError(f"unknown step of the user: {action.kind}")


def after_actions(ledger: Ledger) -> Ledger:
    """The household's books once the user has voided and corrected what the ledger says.

    A voided row is gone from the books although its statement still lists it. A corrected row
    moves to another category. Uploading again or replacing a statement changes nothing.
    """
    voided = {a.event for a in ledger.actions if a.kind == VOID_ENTRY}
    corrected = {a.event: a.category for a in ledger.actions if a.kind == CORRECT_CATEGORY}
    rows = tuple(
        replace(row, category=corrected.get(row.event, row.category)) for row in ledger.rows if row.event not in voided
    )
    return replace(ledger, rows=rows)


def render_statement(ledger: Ledger, statement: Statement) -> bytes:
    """One statement as a CSV export that the importer of the product reads."""
    account = ledger.accounts[statement.account]
    if account.institution == "DBS":
        date_header, text_header, debit, credit = (
            "Transaction Date",
            "Transaction Ref1",
            "Debit Amount",
            "Credit Amount",
        )
    else:
        date_header, text_header, debit, credit = "Transaction Date", "Description", "Debit", "Credit"
    opening = ledger.balance(account.key, statement.start - timedelta(days=1))
    listed = ledger.listed(statement)
    closing = opening + sum((row.amount for row, _ in listed), Decimal("0"))

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["Account Holder", statement.holder])
    writer.writerow([])
    writer.writerow(
        [
            date_header,
            text_header,
            debit,
            credit,
            "Balance",
            "Currency",
            "Statement Currency",
            "Statement Period Start",
            "Statement Period End",
            "Statement Opening Balance",
            "Statement Closing Balance",
        ]
    )
    running = opening
    for row, text in listed:
        running += row.amount
        writer.writerow(
            [
                row.day.isoformat(),
                text,
                f"{-row.amount:.2f}" if row.amount < 0 else "",
                f"{row.amount:.2f}" if row.amount > 0 else "",
                f"{running:.2f}",
                account.currency,
                account.currency,
                statement.start.isoformat(),
                statement.end.isoformat(),
                f"{opening:.2f}",
                f"{closing:.2f}",
            ]
        )
    return out.getvalue().encode("utf-8")


# A figure is named by the report that shows it and the line in that report.
Figures = dict[tuple[str, str], Decimal]


def balance_sheet_key(day: date) -> str:
    return f"balance sheet {day.isoformat()}"


INCOME_STATEMENT = "income statement"
CASH_FLOW = "cash flow"


def in_transit(ledger: Ledger, on: date, *, between_uploaded: bool = False) -> Decimal:
    """Money that has left one place and not reached another the books know, in the base currency.

    ``between_uploaded`` keeps only the money whose other side is a statement of the household. It
    leaves out money sent to an account whose statement was never uploaded.
    """
    return -sum(
        (
            ledger.base_amount(r)
            for r in ledger.rows
            if r.category in MOVE_CATEGORIES and r.day <= on and not (between_uploaded and r.event in ledger.external)
        ),
        Decimal("0"),
    )


def cash(ledger: Ledger, on: date) -> Decimal:
    """The household's cash at the end of one day, in the base currency.

    It is what the bank accounts hold plus the money on its way between two uploaded accounts.
    Money sent to a card whose statement was never uploaded has left the household: it is not cash.
    """
    banks = sum(
        (
            ledger.to_base(ledger.balance(a.key, on), a.currency)
            for a in ledger.accounts.values()
            if not a.card and not a.brokerage
        ),
        Decimal("0"),
    )
    return banks + in_transit(ledger, on, between_uploaded=True)


def account_figure(ledger: Ledger, account: Account, on: date) -> Decimal:
    """The line of one account on a balance sheet: the asset it holds, or the debt it carries."""
    value = ledger.to_base(ledger.balance(account.key, on), account.currency)
    return -value if account.card else value


def truth_lines(ledger: Ledger) -> Figures:
    """The leaf figures of the three merged reports. Totals are derived from them."""
    figures: Figures = {}
    for day in ledger.checkpoints():
        report = balance_sheet_key(day)
        for account in ledger.accounts.values():
            figures[report, account.name] = account_figure(ledger, account, day)
        figures[report, IN_TRANSIT] = in_transit(ledger, day)
    for row in ledger.rows:
        if row.category in INCOME_CATEGORIES:
            key = (INCOME_STATEMENT, f"income {row.category}")
            figures[key] = figures.get(key, Decimal("0")) + ledger.base_amount(row)
        elif row.category in EXPENSE_CATEGORIES:
            key = (INCOME_STATEMENT, f"expense {row.category}")
            figures[key] = figures.get(key, Decimal("0")) - ledger.base_amount(row)
    figures[CASH_FLOW, "beginning cash"] = cash(ledger, ledger.start - timedelta(days=1))
    figures[CASH_FLOW, "ending cash"] = cash(ledger, ledger.end)
    return figures


def totals(ledger: Ledger, lines: Figures) -> Figures:
    """The totals of a set of leaf figures, for the truth and for the product alike."""
    out: Figures = {}
    debts = {a.name for a in ledger.accounts.values() if a.card}
    for day in ledger.checkpoints():
        report = balance_sheet_key(day)
        liabilities = sum((v for (r, line), v in lines.items() if r == report and line in debts), Decimal("0"))
        assets = sum((v for (r, line), v in lines.items() if r == report and line not in debts), Decimal("0"))
        out[report, "total assets"] = assets
        out[report, "total liabilities"] = liabilities
        out[report, "net worth"] = assets - liabilities
    income = sum(
        (v for (r, line), v in lines.items() if r == INCOME_STATEMENT and line.startswith("income ")), Decimal("0")
    )
    expenses = sum(
        (v for (r, line), v in lines.items() if r == INCOME_STATEMENT and line.startswith("expense ")), Decimal("0")
    )
    out[INCOME_STATEMENT, "total income"] = income
    out[INCOME_STATEMENT, "total expenses"] = expenses
    out[INCOME_STATEMENT, "net income"] = income - expenses
    zero = Decimal("0")
    out[CASH_FLOW, "net change in cash"] = lines.get((CASH_FLOW, "ending cash"), zero) - lines.get(
        (CASH_FLOW, "beginning cash"), zero
    )
    return out
