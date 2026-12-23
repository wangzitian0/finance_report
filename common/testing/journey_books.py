"""The rules that the books of every journey must satisfy after the journey ends.

Two checks apply them: ``apps/backend/tests/_support/journey_invariants.py``
reads the books of an integration journey from the database, and
``tests/e2e/_books.py`` reads the books of a browser journey from the public
API of its users. Standard library only: the browser journeys also run where
the backend is not installed.

An entry, a line and an account are read by attribute, so an ORM row and a row
parsed from the API both fit:

- entry: ``id``, ``user_id``, ``memo``, ``status``, ``entry_date``, ``lines``,
  ``void_reversal_entry_id``
- line: ``account_id``, ``direction``, ``amount``, ``currency``, ``fx_rate``
- account: ``user_id``, ``type``
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

POSTED = ("posted", "reconciled")
NO_POSTED_ENTRY = "no_posted_entry: the journey posted no entry, so no invariant was exercised"
STATEMENT_NAMES = ("balance sheet", "income statement", "cash flow")

_ENTRY_TOLERANCE = Decimal("0.01")
_CENT = Decimal("0.01")
_ZERO = Decimal("0")
_ISO_DATE_SUFFIX = re.compile(r" on \d{4}-\d{2}-\d{2}$")
_OWNER_PREFIX = re.compile(r"\buser [0-9a-f]{8}-[0-9a-f-]{27}: ")
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def normalize(violations: Sequence[str]) -> list[str]:
    """Sorted, with the ids that differ from run to run removed."""
    return sorted(_ID.sub("<id>", _OWNER_PREFIX.sub("", violation)) for violation in violations)


def money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_EVEN)


def _base_amount(line: Any, base: str) -> Decimal | None:
    if line.currency.upper() == base:
        return line.amount
    return None if line.fx_rate is None else line.amount * line.fx_rate


def _signed(line: Any, amount: Decimal) -> Decimal:
    """Debit positive, credit negative."""
    return amount if line.direction == "DEBIT" else -amount


def active_entries(entries: Sequence[Any]) -> list[Any]:
    """The posted entries that count. A voided entry and its reversal cancel: neither does."""
    reversals = {entry.void_reversal_entry_id for entry in entries if entry.void_reversal_entry_id}
    return [entry for entry in entries if entry.status in POSTED and entry.id not in reversals]


def ownership_violations(entries: Sequence[Any], accounts: Mapping[Any, Any]) -> list[str]:
    violations = []
    for entry in entries:
        for line in entry.lines:
            account = accounts.get(line.account_id)
            if account is None or account.user_id != entry.user_id:
                violations.append(
                    f"line_ownership: entry {entry.id} ({entry.memo!r}) of user {entry.user_id} "
                    f"has a line on account {line.account_id} that the user does not own"
                )
    return violations


def balance_violations(entries: Sequence[Any], base: str) -> list[str]:
    """``entries`` are those of one user. A voided entry is held to the rule too: it was posted once. A draft is not."""
    violations = []
    for entry in entries:
        if entry.status == "draft":
            continue
        amounts = [(line, _base_amount(line, base)) for line in entry.lines]
        if len(amounts) < 2 or any(amount is None for _, amount in amounts):
            violations.append(f"entry_balance: entry {entry.id} ({entry.memo!r}) has no two lines valued in {base}")
            continue
        delta = sum((_signed(line, amount) for line, amount in amounts), _ZERO)
        if abs(delta) > _ENTRY_TOLERANCE:
            violations.append(f"entry_balance: entry {entry.id} ({entry.memo!r}) debits - credits = {delta} {base}")
    return violations


def processing_violations(entries: Sequence[Any], processing_accounts: Collection[Any]) -> list[str]:
    balances: defaultdict[str, Decimal] = defaultdict(Decimal)
    for entry in entries:
        for line in entry.lines:
            if line.account_id in processing_accounts:
                balances[line.currency.upper()] += _signed(line, line.amount)
    return [
        f"processing_not_cleared: {balance} {currency} is still in transit"
        for currency, balance in sorted(balances.items())
        if balance != _ZERO
    ]


def _ledger_net_income(
    entries: Sequence[Any], accounts: Mapping[Any, Any], base: str, *, start: date, end: date
) -> Decimal:
    total = _ZERO
    for entry in entries:
        if not start <= entry.entry_date <= end:
            continue
        for line in entry.lines:
            account = accounts.get(line.account_id)
            amount = _base_amount(line, base)
            if account is not None and amount is not None and account.type in ("INCOME", "EXPENSE"):
                total -= _signed(line, amount)  # income is a credit, expense a debit
    return money(total)


def statement_period(entries: Sequence[Any]) -> tuple[date, date]:
    """The days that the statements of these (active) entries are asked for."""
    return min(e.entry_date for e in entries), max(e.entry_date for e in entries)


def _unbalanced_sheet(user_id: Any, sheet: Mapping[str, Any]) -> list[str]:
    if sheet["is_balanced"]:
        return []
    return [f"articulation: user {user_id}: balance sheet is not balanced (delta {sheet['equation_delta']})"]


def statement_violations(
    user_id: Any,
    responses: Mapping[str, tuple[int, Mapping[str, Any]]],
    entries: Sequence[Any],
    accounts: Mapping[Any, Any],
    base: str,
    *,
    verdict: Callable[..., list[tuple[str, Decimal | None]]],
    oracle: Callable[..., None],
) -> list[str]:
    """The balance sheet, the income statement and the cash flow statement must tell one story.

    ``responses`` holds ``(status code, body)`` of the public API by ``STATEMENT_NAMES``, asked for
    ``statement_period(entries)``. ``verdict`` takes the facts of ``articulation_failures`` and returns its
    failures, ``oracle`` is ``tests/benchmarks/oracles.assert_triple_accounting_articulation``.
    """
    start, end = statement_period(entries)
    refused = [
        f"statement_unavailable: user {user_id}: {name} answered {status}: "
        # Which of the missing dates a refusal names varies from run to run (a set is iterated), so it is cut.
        f"{_ISO_DATE_SUFFIX.sub('', str(body.get('detail')))}"
        for name, (status, body) in responses.items()
        if status != 200
    ]
    ledger_cumulative = _ledger_net_income(entries, accounts, base, start=date.min, end=end)
    ledger_period = _ledger_net_income(entries, accounts, base, start=start, end=end)
    if refused:
        # A statement that answers is still held to the ledger when another one refuses.
        for name, ledger in (("balance sheet", ledger_cumulative), ("income statement", ledger_period)):
            status, body = responses[name]
            if status == 200:
                reported = Decimal(body["net_income"])
                if reported != ledger:
                    refused.append(f"articulation: user {user_id}: {name} net income {reported} != ledger {ledger}")
        status, body = responses["balance sheet"]
        if status == 200:
            refused += _unbalanced_sheet(user_id, body)
        return refused

    sheet, income, cash = (responses[name][1] for name in STATEMENT_NAMES)
    bridge = cash["cash_bridge"]
    summary = cash["summary"]
    failures = verdict(
        balance_sheet_is_balanced=sheet["is_balanced"],
        balance_sheet_equation_delta=Decimal(sheet["equation_delta"]),
        balance_sheet_net_income=Decimal(sheet["net_income"]),
        cumulative_ledger_net_income=ledger_cumulative,
        income_statement_net_income=Decimal(income["net_income"]),
        period_ledger_net_income=ledger_period,
        income_statement_line_count=len(income["income"]) + len(income["expenses"]),
        cash_flow_beginning_cash=Decimal(summary["beginning_cash"]),
        cash_flow_ending_cash=Decimal(summary["ending_cash"]),
        cash_flow_net_cash_flow=Decimal(summary["net_cash_flow"]),
        cash_flow_opening_adjustment=Decimal((bridge or {}).get("opening_stock_adjustment", "0")),
        cash_flow_bridge_reconciles=None if bridge is None else bridge["reconciles"],
        cash_flow_discrepancy=None if bridge is None else Decimal(bridge["discrepancy"]),
        cash_flow_unclassified_cash=None if bridge is None else Decimal(bridge["unclassified_cash"]),
        balance_sheet_total_assets=Decimal(sheet["total_assets"]),
        balance_sheet_total_liabilities=Decimal(sheet["total_liabilities"]),
        balance_sheet_total_equity=Decimal(sheet["total_equity"]),
        balance_sheet_unrealized_fx=Decimal(sheet["unrealized_fx_gain_loss"]),
        balance_sheet_net_worth_adjustment=Decimal(sheet["net_worth_adjustment_gain_loss"]),
        balance_sheet_cta_adjustment=Decimal(sheet["cta_adjustment"]),
        missing_fx_pairs=[str(w) for report in (sheet, income, cash) for w in report.get("fx_warnings", [])],
    )
    cash_detail = (
        ""
        if bridge is None
        else f"; unclassified cash {bridge['unclassified_cash']}, discrepancy {bridge['discrepancy']}"
    )
    violations = [
        f"articulation: user {user_id}: {code} (delta {delta}"
        f"{cash_detail if code == 'cash_flow_bridge_failed' else ''})"
        for code, delta in failures
    ]
    # ``proof_state`` says how well the cash flow is evidenced, not whether the statements agree. A journey that
    # types its entries by hand has no statement to prove its cash with, so the claim is not asserted here.
    try:
        oracle(sheet, income, cf_stmt={key: value for key, value in cash.items() if key != "proof_state"})
    except AssertionError as error:
        violations.append(f"articulation: user {user_id}: {error}")
    return violations


def articulation_failures(
    *,
    balance_sheet_is_balanced: bool,
    balance_sheet_equation_delta: Decimal,
    balance_sheet_net_income: Decimal,
    cumulative_ledger_net_income: Decimal,
    income_statement_net_income: Decimal,
    period_ledger_net_income: Decimal,
    income_statement_line_count: int,
    cash_flow_beginning_cash: Decimal,
    cash_flow_ending_cash: Decimal,
    cash_flow_net_cash_flow: Decimal,
    cash_flow_opening_adjustment: Decimal,
    cash_flow_bridge_reconciles: bool | None,
    cash_flow_discrepancy: Decimal | None,
    cash_flow_unclassified_cash: Decimal | None,
    balance_sheet_total_assets: Decimal,
    balance_sheet_total_liabilities: Decimal,
    balance_sheet_total_equity: Decimal,
    balance_sheet_unrealized_fx: Decimal,
    balance_sheet_net_worth_adjustment: Decimal,
    balance_sheet_cta_adjustment: Decimal,
    missing_fx_pairs: Sequence[str],
) -> list[tuple[str, Decimal | None]]:
    """``(code, delta)`` of the failures, as ``verify_three_statement_articulation`` of ``src.reporting`` gives them.

    For the browser check, which does not import the backend. ``tests/ledger/test_journey_invariants.py``
    holds the two to the same verdicts.
    """
    failures: list[tuple[str, Decimal | None]] = []

    recomputed = money(
        balance_sheet_total_assets
        - money(
            balance_sheet_total_liabilities
            + balance_sheet_total_equity
            + balance_sheet_net_income
            + balance_sheet_unrealized_fx
            + balance_sheet_net_worth_adjustment
            + balance_sheet_cta_adjustment
        )
    )
    matches = recomputed == money(balance_sheet_equation_delta)
    delta = balance_sheet_equation_delta if matches else recomputed
    if not (balance_sheet_is_balanced and matches and abs(delta) < _CENT):
        failures.append(("balance_sheet_equation_failed", delta))

    cumulative_delta = balance_sheet_net_income - cumulative_ledger_net_income
    period_delta = income_statement_net_income - period_ledger_net_income
    period_tolerance = Decimal("0.005") * max(1, income_statement_line_count)
    if cumulative_delta != _ZERO or abs(period_delta) > period_tolerance:
        failures.append(
            ("statement_net_income_mismatch", cumulative_delta if cumulative_delta != _ZERO else period_delta)
        )

    cash_delta = (cash_flow_ending_cash - cash_flow_beginning_cash) - (
        cash_flow_net_cash_flow + cash_flow_opening_adjustment
    )
    if cash_delta != _ZERO:
        failures.append(("cash_flow_rollforward_failed", cash_delta))
    if (
        cash_flow_bridge_reconciles is False
        or cash_flow_discrepancy not in (None, _ZERO)
        or cash_flow_unclassified_cash not in (None, _ZERO)
    ):
        failures.append(
            (
                "cash_flow_bridge_failed",
                cash_flow_discrepancy if cash_flow_discrepancy not in (None, _ZERO) else cash_flow_unclassified_cash,
            )
        )

    if any(pair.strip() for pair in missing_fx_pairs if pair):
        failures.append(("missing_fx_rates", None))
    return failures
