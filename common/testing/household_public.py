"""A second book: the real transactions of a public ledger, on statements that this harness lays out.

The source is the ledger-cli file in which Hack Club kept its books, published under the ODC
Attribution License. It is fetched at run time, at a pinned commit and checksum, and is never
part of this repository. It is read as untrusted data by the strict parser below, and no error
message quotes it.

Real: the dates, amounts, accounts and categories. Generated here: the statement layouts, the
account numbers and the descriptions. The payee of a transaction names people, so a statement
prints one token for each distinct payee instead, and no name can reach a page, a log or a
report.

The truth is what a bank statement can show: one row for each posting to a bank account, filed by
the account on the other side. The ledger's own totals, which also hold what people paid from
their own pocket, are stated beside it.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import httpx

from common.testing import household_ledger as truth
from common.testing.household_client import RunFailed

SOURCE_URL = "https://github.com/hackclub/ledger"
COMMIT = "7826fb0254c211c7d0fa525aff6ec2ba363ca6ff"
FILE_URL = f"https://raw.githubusercontent.com/hackclub/ledger/{COMMIT}/main.ledger"
SHA256 = "22d721cd68043385369b158bf6427dbc1893f5d98d3575dc059ffc1512727920"
ATTRIBUTION = (
    f"Contains information from the books of Hack Club ({SOURCE_URL}, commit {COMMIT[:7]}), "
    "which is made available under the ODC Attribution License (ODC-By) 1.0"
)
ATTEMPTS = 3
# Four months that hold a move from one bank to another, with its two transfers.
WINDOW = (date(2016, 9, 1), date(2016, 12, 31))
# Their account: our key, name, institution and an invented account number.
BANKS = {
    "Assets:Wells Fargo:Checking": ("wf_checking", "Wells Fargo Checking", "Wells Fargo", "204-118-3391"),
    "Assets:Wells Fargo:Savings": ("wf_savings", "Wells Fargo Savings", "Wells Fargo", "204-118-7742"),
    "Assets:Chase:Checking": ("chase_checking", "Chase Checking", "Chase", "630-552-9018"),
}
HOLDER = "HACK CLUB"
REIMBURSEMENT = "Liabilities:Reimbursement"
# Their expense and income accounts, and our category: the first pattern that matches wins.
RULES: tuple[tuple[str, str, str], ...] = (
    ("Expenses: …:Transportation:Air", r"^Expenses:.*:Transportation:Air$", "TRAVEL"),
    ("Expenses: …:Transportation:Ground", r"^Expenses:.*:Transportation:Ground$", "TRANSPORT"),
    ("Expenses: …:Accommodation", r"^Expenses:.*:Accommodation$", "TRAVEL"),
    ("Expenses: …:Food", r"^Expenses:.*:Food$", "DINING"),
    ("Expenses:Operating:Bank", r"^Expenses:Operating:Bank$", "FEES"),
    ("Expenses:Operating:Office:Rent", r"^Expenses:Operating:Office:Rent$", "HOUSING"),
    ("Expenses:Operating:Office:Supplies", r"^Expenses:Operating:Office:Supplies$", "SHOPPING"),
    ("Expenses:Operating:Insurance", r"^Expenses:Operating:Insurance$", "INSURANCE"),
    ("Expenses: any other, salaries paid included", r"^Expenses:", "OTHER_EXPENSE"),
    ("Income:Bank Interest", r"^Income:Bank Interest$", "INTEREST"),
    ("Income: any other", r"^Income:", "OTHER_INCOME"),
)
# The rules that the side of the money decides, not the account alone.
MONEY_RULES = (
    ("an Expenses account, money in", "REFUND"),
    ("an Income account, money out", "OTHER_EXPENSE"),
    (f"{REIMBURSEMENT} (any person)", "OTHER_EXPENSE"),
    ("a second bank account", "TRANSFER"),
)
_HEADER = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})(?:\s+[*!])?(?:\s+\([^)]*\))?\s+(\S.*)$")
_AMOUNT = re.compile(r"^(-)?\$(-)?(\d{1,3}(?:,\d{3})*|\d+)(\.\d{1,2})?$")


@dataclass(frozen=True, slots=True)
class Transaction:
    line: int
    day: date
    payee: str
    postings: tuple[tuple[str, Decimal], ...]


@dataclass(frozen=True, slots=True)
class PublicBook:
    ledger: truth.Ledger
    # The ledger's own income and expenses of the window, and the part no bank statement shows.
    own: dict[str, Decimal]


def fetch(*, transport: httpx.BaseTransport | None = None, sha256: str = SHA256, pause: float = 2.0) -> str:
    """The pinned file, or ``RunFailed``: there is no second book without it."""
    problem = ""
    with httpx.Client(transport=transport, timeout=30, follow_redirects=True) as client:
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(pause)
            try:
                response = client.get(FILE_URL)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                problem = type(exc).__name__
                continue
            if (found := hashlib.sha256(response.content).hexdigest()) != sha256:
                raise RunFailed(f"the public ledger has sha256 {found}, not the pinned {sha256}")
            return response.content.decode("utf-8")
    raise RunFailed(f"the public ledger could not be fetched from {FILE_URL}: {problem}")


def _refuse(line: int, what: str) -> RunFailed:
    return RunFailed(f"the public ledger, line {line}: {what}")


def parse(text: str) -> list[Transaction]:
    """The transactions of the file. Only the syntax it uses is read; anything else is refused."""
    found: list[Transaction] = []
    header: tuple[int, date, str] | None = None
    postings: list[tuple[str, Decimal | None]] = []

    def close() -> None:
        if header is None:
            return
        line, day, payee = header
        stated = [amount for _, amount in postings if amount is not None]
        missing = len(postings) - len(stated)
        if len(postings) < 2 or missing > 1 or (not missing and sum(stated) != 0):
            raise _refuse(line, "the transaction does not balance")
        rest = -sum(stated, Decimal("0"))
        balanced = tuple((account, rest if amount is None else amount) for account, amount in postings)
        found.append(Transaction(line, day, payee, balanced))

    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            close()
            header, postings = None, []
        elif stripped.startswith(";"):
            continue
        elif line[0] in " \t":
            if header is None:
                raise _refuse(number, "a posting outside a transaction")
            parts = re.split(r"\s{2,}|\t+", stripped.split(";")[0].strip(), maxsplit=1)
            postings.append((parts[0], _money(parts[1], number) if len(parts) > 1 else None))
        else:
            close()
            match = _HEADER.match(stripped)
            if not match:
                raise _refuse(number, "not the first line of a transaction")
            year, month, day, payee = match.groups()
            header, postings = (number, date(int(year), int(month), int(day)), payee.strip()), []
    close()
    return found


def _money(written: str, line: int) -> Decimal:
    match = _AMOUNT.match(written.strip())
    if not match:
        raise _refuse(line, "an amount that is not dollars and cents")
    first, second, whole, cents = match.groups()
    value = Decimal(whole.replace(",", "") + (cents or "")).quantize(truth.CENT)
    return -value if first or second else value


def category_of(account: str, amount: Decimal) -> str:
    """Our category of the money ``amount`` of a bank account whose other side is ``account``."""
    if account.startswith(f"{REIMBURSEMENT}:"):
        return "OTHER_EXPENSE" if amount < 0 else "REFUND"
    for _, pattern, category in RULES:
        if re.match(pattern, account):
            if account.startswith("Expenses:") and amount > 0:
                return "REFUND"
            if account.startswith("Income:") and amount < 0:
                return "OTHER_EXPENSE"
            return category
    raise RunFailed("the public ledger books a bank account against an account that no rule maps")


def mapping_table() -> list[tuple[str, str]]:
    return [*((label, category) for label, _, category in RULES), *MONEY_RULES]


def build(transactions: Sequence[Transaction], start: date, end: date) -> PublicBook:
    """The window as a household's books: rows, opening balances and one statement a month."""
    for transaction in transactions:
        for account, _ in transaction.postings:
            if account.startswith("Assets:") and account not in BANKS:
                raise _refuse(transaction.line, "an Assets account that is not a bank account")
    ordered = sorted(transactions, key=lambda t: t.day)
    openings = dict.fromkeys(BANKS, Decimal("0.00"))
    for transaction in ordered:
        if transaction.day < start:
            for account, amount in transaction.postings:
                if account in BANKS:
                    openings[account] += amount

    own = {name: Decimal("0.00") for name in ("income", "expenses", "expenses no bank statement shows")}
    rows: list[truth.Row] = []
    tokens: dict[str, str] = {}
    for transaction in ordered:
        if not start <= transaction.day <= end:
            continue
        bank = [(a, v) for a, v in transaction.postings if a in BANKS]
        other = [(a, v) for a, v in transaction.postings if a not in BANKS]
        spent = sum((v for a, v in other if a.startswith("Expenses:")), Decimal("0"))
        own["expenses"] += spent
        own["income"] -= sum((v for a, v in other if a.startswith("Income:")), Decimal("0"))
        if not bank:
            own["expenses no bank statement shows"] += spent
            continue
        event = f"t{transaction.line:05d}"
        if not other:
            if len(bank) != 2 or bank[0][0] == bank[1][0]:
                raise _refuse(transaction.line, "a move that is not from one bank account to another")
            for (account, amount), (counterpart, _) in (bank, bank[::-1]):
                towards = "TO" if amount < 0 else "FROM"
                text = f"TRANSFER {towards} {BANKS[counterpart][1].upper()}"
                rows.append(truth.Row(event, "TRANSFER", BANKS[account][0], transaction.day, amount, text))
            continue
        if len({account for account, _ in bank}) != 1:
            raise _refuse(transaction.line, "a transaction of two bank accounts and a third account")
        # One line of a statement has one category: that of the largest part.
        counterpart = max(other, key=lambda posting: abs(posting[1]))[0]
        token = tokens.setdefault(transaction.payee, f"PAYEE {len(tokens) + 1:03d}")
        for position, (account, amount) in enumerate(bank):
            rows.append(
                truth.Row(
                    f"{event}-{position}",
                    category_of(counterpart, amount),
                    BANKS[account][0],
                    transaction.day,
                    amount,
                    token,
                    # Money paid back to a person: a statement can not say what it paid for.
                    unanswered=counterpart.startswith(REIMBURSEMENT),
                )
            )

    accounts = {
        key: truth.Account(key, name, institution, "USD", openings[source], card=False, number=number)
        for source, (key, name, institution, number) in BANKS.items()
    }
    ledger = truth.Ledger(
        start=start,
        end=end,
        base_currency="USD",
        rates={},
        accounts=accounts,
        rows=tuple(rows),
        external={},
        statements=tuple(_statements(rows, start, end)),
    )
    truth.check(ledger)
    return PublicBook(ledger, own)


def _statements(rows: Sequence[truth.Row], start: date, end: date) -> list[truth.Statement]:
    """One statement for each account and month that has a row."""
    statements = []
    month = start.replace(day=1)
    while month <= end:
        following = (month + timedelta(days=32)).replace(day=1)
        for key, *_ in BANKS.values():
            if any(r.account == key and month <= r.day < following for r in rows):
                statements.append(
                    truth.Statement(
                        id=f"{key.replace('_', '-')}-{month:%Y-%m}",
                        account=key,
                        start=month,
                        end=following - timedelta(days=1),
                        holder=HOLDER,
                        reworded={},
                        format=truth.PDF,
                    )
                )
        month = following
    return statements


def load() -> PublicBook:
    return build(parse(fetch()), *WINDOW)
