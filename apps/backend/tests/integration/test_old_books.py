"""Books that the old path made are worked out again from the rows, and what a person said stays."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.audit import JournalEntrySourceType
from src.book.orm.tables import Judgement
from src.extraction import BankStatementStatus
from src.extraction.orm.layer2 import AtomicTransaction
from src.identity.extension.sql import User
from src.ledger import AccountType, post_journal_entry, replace_derived_entries
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry
from src.old_books import convert_old_books
from src.old_tables import ClassificationRule, ClassificationStatus, RuleType, TransactionClassification
from tests.api._statement_router_fixtures import add_statement
from tests.integration.test_core_journeys_books import _flows, model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import _account, _balances, _bank_csv, _get, _money, _upload
from tests.ledger._ledger_helpers import create_test_journal_entry

pytestmark = [pytest.mark.integration, pytest.mark.uc("UC-11")]

ROWS = [("2026-01-05", "PAY ACME", "", "500.00"), ("2026-01-10", "XK 4471", "40.00", "")]


async def _old_entry(db: AsyncSession, user_id, on: date, debit: str, credit: str, amount: str, source_id=None):
    """An entry as the old path booked it."""
    lines = [
        {"account_id": UUID(account), "direction": direction, "amount": Decimal(amount), "currency": "SGD"}
        for account, direction in ((debit, "DEBIT"), (credit, "CREDIT"))
    ]
    entry = await create_test_journal_entry(
        db,
        user_id,
        on,
        "Booked by the old path",
        lines,
        source_type=JournalEntrySourceType.AUTO_PARSED,
        source_id=source_id or uuid4(),
    )
    await post_journal_entry(db, entry.id, user_id)
    return entry.id


async def test_old_books_are_worked_out_again(
    client: AsyncClient, db: AsyncSession, test_user, model_names_rows, db_engine
) -> None:
    model_names_rows({"PAY ACME": "SALARY"})
    user_id = test_user.id
    bank = await _account(client, "DBS Savings", "ASSET")
    other = await _account(client, "Old Bank", "ASSET")
    loan = await _account(client, "Home Loan", "LIABILITY")
    salary = await _account(client, "Old Salary", "INCOME")
    spent = await _account(client, "Old Spending", "EXPENSE")
    # One entry that a person typed, for the bank and for a loan without statements.
    typed = await client.post(
        "/accounts/opening-balances", json={"entry_date": "2025-12-31", "balances": {bank: "1000.00", loan: "9000.00"}}
    )
    assert typed.status_code == 201, typed.text
    january = _bank_csv("2026-01-01", "2026-01-31", "1000.00", "1460.00", ROWS)
    await _upload(client, "january.csv", january, "DBS", account_id=bank)

    # What the old path left: its entries, a person's category for one row, and nothing of the book.
    await replace_derived_entries(db, user_id, "SGD", [])
    await db.execute(delete(Judgement).where(Judgement.user_id == user_id))
    rows = {
        row.description: row.id
        for row in await db.scalars(select(AtomicTransaction).where(AtomicTransaction.user_id == user_id))
    }
    pay = await _old_entry(db, user_id, date(2026, 1, 5), bank, salary, "500.00", rows["PAY ACME"])
    named = await _old_entry(db, user_id, date(2026, 1, 10), spent, bank, "40.00", rows["XK 4471"])
    rule = ClassificationRule(
        user_id=user_id,
        created_by=user_id,
        rule_name="said by a person",
        version_number=1,
        effective_date=date(2026, 1, 1),
        rule_type=RuleType.ML_MODEL,
        rule_config={},
    )
    db.add(rule)
    await db.flush()
    db.add(
        TransactionClassification(
            atomic_txn_id=rows["XK 4471"],
            rule_version_id=rule.id,
            status=ClassificationStatus.APPLIED,
            tags={"category": "UTILITIES", "corrected_by_user": True},
        )
    )
    # A file whose rows were never stored: nothing can work its entry out again.
    unstored = await add_statement(
        db, user_id, "no-stored-rows", status=BankStatementStatus.APPROVED, account_id=other, currency="SGD"
    )
    unstored.opening_balance, unstored.closing_balance = Decimal("100.00"), Decimal("95.00")
    kept = await _old_entry(db, user_id, date(2026, 1, 15), spent, other, "5.00")
    # A second person: their only file has no stored rows, so every entry stays. Their book is still made.
    second = User(email="second@example.com", hashed_password="x")
    db.add(second)
    # What the old path asked for on a file. Nobody can do it any more.
    unstored.validation_error = "Economic review required: intent_missing"
    await db.flush()
    second_id = second.id
    theirs = [
        Account(user_id=second_id, name=name, type=kind, currency="SGD")
        for name, kind in (("Lost Rows Bank", AccountType.ASSET), ("Their Spending", AccountType.EXPENSE))
    ]
    db.add_all(theirs)
    await db.flush()
    lost = await add_statement(
        db, second_id, "lost-rows", status=BankStatementStatus.APPROVED, account_id=theirs[0].id, currency="SGD"
    )
    lost.opening_balance, lost.closing_balance = Decimal("100.00"), Decimal("95.00")
    only_kept = await _old_entry(db, second_id, date(2026, 1, 15), str(theirs[1].id), str(theirs[0].id), "5.00")
    await db.commit()
    assert [(await _balances(client))[name] for name in ("DBS Savings", "Old Spending")] == [
        Decimal("1460.00"),
        Decimal("45.00"),
    ]

    sessions = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    voided: list[set] = []
    for _ in range(2):
        await convert_old_books(sessions)
        await db.rollback()
        entries = await db.scalars(
            select(JournalEntry).where(JournalEntry.user_id == user_id).execution_options(populate_existing=True)
        )
        status = {entry.id: entry.status.value for entry in entries}
        assert (status[pay], status[named], status[kept]) == ("void", "void", "posted")
        voided.append({entry_id for entry_id, of in status.items() if of == "void"})

        assert await _flows(client) == _money("500.00", "45.00", "455.00")
        new = await _balances(client)
        assert [new[name] for name in ("DBS Savings", "Home Loan", "Old Spending")] == [
            Decimal("1460.00"),
            Decimal("9000.00"),
            Decimal("5.00"),
        ]
        assert new["Expense - Utilities"] == Decimal("40.00")
        [by_person] = [of for of in (await _get(client, "/book/payers"))["items"] if of["by_person"]]
        assert (by_person["payer"], by_person["category"]) == ("out XK", "UTILITIES")
    await db.refresh(unstored)
    assert unstored.validation_error is None
    # The list of entries shows each payment once, and the voided ones only under their status.
    listed = {shown: (await _get(client, f"/journal-entries{shown}"))["items"] for shown in ("", "?status_filter=void")}
    assert {entry["status"] for entry in listed[""]} == {"posted"} and not [
        entry for entry in listed[""] if entry["memo"].startswith("VOID")
    ]
    assert {entry["id"] for entry in listed["?status_filter=void"]} == {str(entry_id) for entry_id in voided[0]}
    # The second start finds nothing to void.
    assert voided[0] == voided[1]
    theirs_now = await db.scalars(select(JournalEntry).where(JournalEntry.user_id == second_id))
    of_second = {entry.id: (entry.source_type, entry.status.value) for entry in theirs_now}
    assert of_second.pop(only_kept) == (JournalEntrySourceType.AUTO_PARSED, "posted")
    assert {source for source, _ in of_second.values()} == {JournalEntrySourceType.BOOK}
