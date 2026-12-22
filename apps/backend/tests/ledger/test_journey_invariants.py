"""The post-journey check reports each broken invariant, over books that are broken on purpose.

The integration journeys rely on ``journey_violations`` to fail. A check that
stopped seeing a violation would pass them all, so each violation is planted here
through the ORM, past the services that refuse it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import text

from src.ledger import AccountType, Direction, JournalEntryStatus
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from tests._support.journey_invariants import journey_violations
from tests.factories import UserFactory


async def _account(db, user_id, name: str, kind: AccountType, **fields) -> Account:
    account = Account(user_id=user_id, name=name, type=kind, currency="SGD", **fields)
    db.add(account)
    await db.flush()
    return account


async def _post(db, user_id, debit: Account, credit: Account, amount: str, *, credited: str | None = None) -> None:
    """Commit a posted entry with the database triggers off, so that even a state they refuse can be planted."""
    await db.execute(text("SET LOCAL session_replication_role = replica"))
    entry = JournalEntry(user_id=user_id, entry_date=date(2026, 3, 1), memo="planted", status=JournalEntryStatus.POSTED)
    entry.lines = [
        JournalLine(account_id=debit.id, direction=Direction.DEBIT, amount=Decimal(amount), currency="SGD"),
        JournalLine(
            account_id=credit.id, direction=Direction.CREDIT, amount=Decimal(credited or amount), currency="SGD"
        ),
    ]
    db.add(entry)
    await db.commit()


def _codes(violations: list[str]) -> set[str]:
    return {violation.split(":", 1)[0] for violation in violations}


async def test_sound_books_break_nothing(db, db_engine, test_user) -> None:
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    salary = await _account(db, test_user.id, "Salary", AccountType.INCOME)
    await _post(db, test_user.id, bank, salary, "100.00")

    assert await journey_violations(db_engine) == []


async def test_a_ledger_with_no_posted_entry_is_a_violation(db, db_engine, test_user) -> None:
    assert _codes(await journey_violations(db_engine)) == {"no_posted_entry"}


async def test_an_entry_whose_debits_differ_from_its_credits_is_a_violation(db, db_engine, test_user) -> None:
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    salary = await _account(db, test_user.id, "Salary", AccountType.INCOME)
    await _post(db, test_user.id, bank, salary, "100.00", credited="90.00")

    violations = await journey_violations(db_engine)

    assert {"entry_balance", "accounting_equation", "articulation"} <= _codes(violations), violations


async def test_a_line_on_another_users_account_is_a_violation(db, db_engine, test_user) -> None:
    other = await UserFactory.create_async(db)
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    foreign = await _account(db, other.id, "Their salary", AccountType.INCOME)
    await _post(db, test_user.id, bank, foreign, "100.00")

    violations = await journey_violations(db_engine)

    assert "line_ownership" in _codes(violations), violations


async def test_money_left_in_processing_is_a_violation(db, db_engine, test_user) -> None:
    bank = await _account(db, test_user.id, "Bank", AccountType.ASSET)
    processing = await _account(db, test_user.id, "Processing", AccountType.ASSET, code="1199", is_system=True)
    await _post(db, test_user.id, processing, bank, "25.00")

    violations = await journey_violations(db_engine)

    assert "processing_not_cleared: 25.00 SGD is still in transit" in violations, violations
