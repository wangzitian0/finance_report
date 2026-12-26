from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.audit import JournalEntrySourceType
from src.ledger import (
    AccountType,
    Direction,
    initialize_opening_positions,
    list_opening_positions,
)
from src.ledger.extension.posting import submit_system_journal_entry
from src.ledger.orm.journal import JournalEntry
from tests.factories import UserFactory
from tests.ledger._ledger_helpers import make_account, make_entry, old_anchor
from tests.query_budget import capture_sql

RECORD_COUNT = 6
ACTIVITY_COUNT = 20
PROJECTION_SQL_BUDGET = 6


async def _seed_openings_and_activity(sessions) -> tuple[UUID, list[UUID], UUID, UUID]:
    async with sessions() as setup:
        user = await UserFactory.create_async(setup, email=f"opening-budget-{uuid4()}@example.invalid")
        accounts = [
            await make_account(setup, user.id, f"Opening {index}", AccountType.ASSET) for index in range(RECORD_COUNT)
        ]
        for index, account in enumerate(accounts):
            entry = await initialize_opening_positions(
                setup,
                user.id,
                entry_date=date(2026, 1, 1),
                balances={account.id: Decimal(100 + index)},
                currency="SGD",
                base_currency="SGD",
            )
        await setup.refresh(entry, ["lines"])
        equity_id = next(line.account_id for line in entry.lines if line.account_id != accounts[-1].id)
        legacy = await make_account(setup, user.id, "Legacy opening", AccountType.ASSET)
        legacy_entry = await make_entry(
            setup,
            user.id,
            [(legacy.id, Direction.DEBIT, "50"), (equity_id, Direction.CREDIT, "50")],
            entry_date=date(2026, 1, 1),
            memo="Historical opening balance",
            source_type=JournalEntrySourceType.SYSTEM,
            **await old_anchor(setup, user.id),
        )
        for index in range(ACTIVITY_COUNT):
            await submit_system_journal_entry(
                setup,
                user_id=user.id,
                entry_date=date(2026, 1, 2 + index),
                memo=f"Anchored activity {index}",
                base_currency="SGD",
                lines_data=[
                    {"account_id": legacy.id, "direction": Direction.DEBIT, "amount": Decimal("1"), "currency": "SGD"},
                    {"account_id": equity_id, "direction": Direction.CREDIT, "amount": Decimal("1"), "currency": "SGD"},
                ],
            )
        await setup.commit()
        return user.id, [a.id for a in accounts], legacy.id, legacy_entry.id


async def test_opening_projection_statement_budget(db_engine) -> None:
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    user_id, account_ids, legacy_id, legacy_entry_id = await _seed_openings_and_activity(sessions)
    loaded_entry_ids: set = set()

    def _loaded(target: JournalEntry, _ctx) -> None:
        loaded_entry_ids.add(target.id)

    async with sessions() as session:
        event.listen(JournalEntry, "load", _loaded)
        try:
            with capture_sql(db_engine) as stmts:
                positions = await list_opening_positions(session, user_id=user_id, as_of=date(2026, 1, 31))
        finally:
            event.remove(JournalEntry, "load", _loaded)

    by_account = {p.account_id: p for p in positions}
    assert set(by_account) == {*account_ids, legacy_id}
    assert {by_account[aid].amount for aid in account_ids} == {Decimal(100 + i) for i in range(RECORD_COUNT)}
    assert by_account[legacy_id].amount == Decimal("50") and by_account[legacy_id].journal_entry_id == legacy_entry_id
    assert loaded_entry_ids == {legacy_entry_id}  # a record is read without its journal entry
    assert len(stmts) <= PROJECTION_SQL_BUDGET
