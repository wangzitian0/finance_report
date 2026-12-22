"""The invariants that the books of every journey must satisfy after the journey ends.

``assert_journey_invariants`` reads what the journey committed and returns each
violation at once. ``tests/integration/conftest.py`` runs it after every
integration test, so a journey gets it without code of its own.

The ledger facts (entry balance, line ownership, the processing account, net
income) are recomputed here from the stored rows. The statements are read
through the public API, as each user that posted an entry.

The checks fail when the journey posted no entry: each of them would pass over
an empty ledger.
"""

from __future__ import annotations

import importlib.util
import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from src.audit.money import to_money
from src.identity import create_access_token, get_effective_base_currency
from src.ledger import (
    PROCESSING_ACCOUNT_CODE,
    AccountType,
    Direction,
    JournalEntryStatus,
    verify_accounting_equation,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.reporting import verify_three_statement_articulation

_ORACLES = Path(__file__).resolve().parents[4] / "tests" / "benchmarks" / "oracles.py"
_POSTED = (JournalEntryStatus.POSTED, JournalEntryStatus.RECONCILED)
_ENTRY_TOLERANCE = Decimal("0.01")
_ZERO = Decimal("0")
_ISO_DATE_SUFFIX = re.compile(r" on \d{4}-\d{2}-\d{2}$")


@lru_cache(maxsize=1)
def _oracles() -> ModuleType:
    # By path: ``tests`` is this backend package, so the repository-root ``tests.benchmarks`` has no import name here.
    spec = importlib.util.spec_from_file_location("journey_benchmark_oracles", _ORACLES)
    assert spec is not None and spec.loader is not None, _ORACLES
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_amount(line: JournalLine, base: str) -> Decimal | None:
    if line.currency.upper() == base:
        return line.amount
    return None if line.fx_rate is None else line.amount * line.fx_rate


def _signed(line: JournalLine, amount: Decimal) -> Decimal:
    """Debit positive, credit negative."""
    return amount if line.direction == Direction.DEBIT else -amount


async def count_posted_entries(engine: AsyncEngine) -> int:
    async with _session_maker(engine)() as db:
        db.info["test_arrange_session"] = True
        return len((await db.execute(select(JournalEntry.id).where(JournalEntry.status.in_(_POSTED)))).all())


def _session_maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def journey_violations(engine: AsyncEngine) -> list[str]:
    """Every invariant that the committed books break. Empty means the books are sound."""
    violations: list[str] = []
    async with _session_maker(engine)() as db:
        db.info["test_arrange_session"] = True
        entries = (await db.execute(select(JournalEntry).options(selectinload(JournalEntry.lines)))).scalars().all()
        accounts = {account.id: account for account in (await db.execute(select(Account))).scalars().all()}
        voided_by = {entry.void_reversal_entry_id for entry in entries if entry.void_reversal_entry_id}
        posted = [entry for entry in entries if entry.status in _POSTED]
        if not posted:
            return ["no_posted_entry: the journey posted no entry, so no invariant was exercised"]

        for entry in entries:
            for line in entry.lines:
                account = accounts.get(line.account_id)
                if account is None or account.user_id != entry.user_id:
                    violations.append(
                        f"line_ownership: entry {entry.id} ({entry.memo!r}) of user {entry.user_id} "
                        f"has a line on account {line.account_id} that the user does not own"
                    )

        owners = sorted({entry.user_id for entry in posted}, key=str)
        for user_id in owners:
            base = await get_effective_base_currency(db, user_id=user_id)
            # A voided entry stays balanced too: it was posted once. A draft is not yet held to the rule.
            ever_posted = [e for e in entries if e.user_id == user_id and e.status != JournalEntryStatus.DRAFT]
            violations += _unbalanced_entries(ever_posted, base)

            # The reversal of a voided entry and the voided entry itself cancel: neither counts.
            active = [e for e in posted if e.user_id == user_id and e.id not in voided_by]
            violations += _uncleared_processing(active, accounts)

            try:
                holds = await verify_accounting_equation(db, user_id, base_currency=base)
            except Exception as error:  # noqa: BLE001 - a check that can not run is a violation, not a pass
                violations.append(f"accounting_equation: user {user_id}: {type(error).__name__}: {error}")
            else:
                if not holds:
                    violations.append(f"accounting_equation: user {user_id}: assets != claims on them")

            if active:
                violations += await _statement_violations(user_id, active, accounts, base)
    return violations


def _unbalanced_entries(entries: Sequence[JournalEntry], base: str) -> list[str]:
    violations = []
    for entry in entries:
        amounts = [(line, _base_amount(line, base)) for line in entry.lines]
        if len(amounts) < 2 or any(amount is None for _, amount in amounts):
            violations.append(f"entry_balance: entry {entry.id} ({entry.memo!r}) has no two lines valued in {base}")
            continue
        delta = sum((_signed(line, amount) for line, amount in amounts), _ZERO)
        if abs(delta) > _ENTRY_TOLERANCE:
            violations.append(f"entry_balance: entry {entry.id} ({entry.memo!r}) debits - credits = {delta} {base}")
    return violations


def _uncleared_processing(entries: Sequence[JournalEntry], accounts: dict[UUID, Account]) -> list[str]:
    balances: defaultdict[str, Decimal] = defaultdict(Decimal)
    for entry in entries:
        for line in entry.lines:
            account = accounts.get(line.account_id)
            if account is not None and account.is_system and account.code == PROCESSING_ACCOUNT_CODE:
                balances[line.currency.upper()] += _signed(line, line.amount)
    return [
        f"processing_not_cleared: {balance} {currency} is still in transit"
        for currency, balance in sorted(balances.items())
        if balance != _ZERO
    ]


def _ledger_net_income(
    entries: Sequence[JournalEntry], accounts: dict[UUID, Account], base: str, *, start: date, end: date
) -> Decimal:
    total = _ZERO
    for entry in entries:
        if not start <= entry.entry_date <= end:
            continue
        for line in entry.lines:
            account = accounts.get(line.account_id)
            amount = _base_amount(line, base)
            if account is not None and amount is not None and account.type in (AccountType.INCOME, AccountType.EXPENSE):
                total -= _signed(line, amount)  # income is a credit, expense a debit
    return to_money(total)


def _unbalanced_sheet(user_id: UUID, sheet: dict) -> list[str]:
    if sheet["is_balanced"]:
        return []
    return [f"articulation: user {user_id}: balance sheet is not balanced (delta {sheet['equation_delta']})"]


async def _statement_violations(
    user_id: UUID, entries: Sequence[JournalEntry], accounts: dict[UUID, Account], base: str
) -> list[str]:
    """The balance sheet, the income statement and the cash flow statement must tell one story."""
    from src.main import app

    start = min(entry.entry_date for entry in entries)
    end = max(entry.entry_date for entry in entries)
    period = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    token = create_access_token(data={"sub": str(user_id)})
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as api:
        responses = {
            "balance sheet": await api.get("/reports/balance-sheet", params={"as_of_date": end.isoformat()}),
            "income statement": await api.get("/reports/income-statement", params=period),
            "cash flow": await api.get("/reports/cash-flow", params=period),
        }
    refused = [
        f"statement_unavailable: user {user_id}: {name} answered {response.status_code}: "
        # Which of the missing dates a refusal names varies from run to run (a set is iterated), so it is cut.
        f"{_ISO_DATE_SUFFIX.sub('', str(response.json().get('detail')))}"
        for name, response in responses.items()
        if response.status_code != 200
    ]
    ledger_cumulative = _ledger_net_income(entries, accounts, base, start=date.min, end=end)
    ledger_period = _ledger_net_income(entries, accounts, base, start=start, end=end)
    if refused:
        # A statement that answers is still held to the ledger when another one refuses.
        for name, ledger in (("balance sheet", ledger_cumulative), ("income statement", ledger_period)):
            if responses[name].status_code == 200:
                reported = Decimal(responses[name].json()["net_income"])
                if reported != ledger:
                    refused.append(f"articulation: user {user_id}: {name} net income {reported} != ledger {ledger}")
        if responses["balance sheet"].status_code == 200:
            refused += _unbalanced_sheet(user_id, responses["balance sheet"].json())
        return refused

    sheet, income, cash = (response.json() for response in responses.values())
    bridge = cash["cash_bridge"]
    summary = cash["summary"]
    verdict = verify_three_statement_articulation(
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
        f"articulation: user {user_id}: {failure.code} (delta {failure.delta}"
        f"{cash_detail if failure.code == 'cash_flow_bridge_failed' else ''})"
        for failure in verdict.failures
    ]
    # ``proof_state`` says how well the cash flow is evidenced, not whether the statements agree. A journey that
    # types its entries by hand has no statement to prove its cash with, so the claim is not asserted here.
    try:
        _oracles().assert_triple_accounting_articulation(
            sheet, income, cf_stmt={key: value for key, value in cash.items() if key != "proof_state"}
        )
    except AssertionError as error:
        violations.append(f"articulation: user {user_id}: {error}")
    return violations
