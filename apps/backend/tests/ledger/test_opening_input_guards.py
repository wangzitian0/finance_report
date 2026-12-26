from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from src.audit import JournalEntrySourceType
from src.ledger import (
    AccountType,
    Direction,
    ValidationError,
    initialize_opening_positions,
    list_opening_positions,
)
from src.ledger.extension.posting import submit_system_journal_entry
from src.ledger.orm.journal import JournalEntry
from tests.ledger._ledger_helpers import make_account, make_entry, old_anchor


@pytest.mark.parametrize("case", ["empty", "foreign", "system", "inactive", "numeric", "currency", "tiny_fx"])
async def test_opening_invalid_inputs_leave_no_stock(db, test_user, case: str) -> None:
    account = await make_account(
        db,
        test_user.id,
        "Guarded stock",
        AccountType.ASSET,
        "USD" if case == "tiny_fx" else "SGD",
        is_system=case == "system",
        is_active=case != "inactive",
    )
    balances = (
        {}
        if case == "empty"
        else {uuid4() if case == "foreign" else account.id: 1 if case == "numeric" else Decimal("100")}
    )
    with pytest.raises(ValidationError):
        await initialize_opening_positions(
            db,
            test_user.id,
            entry_date=date(2026, 1, 1),
            balances=balances,
            currency="USD" if case in {"currency", "tiny_fx"} else "SGD",
            base_currency="SGD",
            fx_rates={"USD": Decimal("0.00000001")},
        )
    assert (
        await db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.user_id == test_user.id)) == 0
    )


async def test_an_opening_of_the_old_books_is_not_recreated(db, test_user) -> None:
    asset = await make_account(db, test_user.id, "Legacy bank", AccountType.ASSET)
    equity = await make_account(db, test_user.id, "Legacy equity", AccountType.EQUITY, is_system=True, code="3199")
    entry = await make_entry(
        db,
        test_user.id,
        [(asset.id, Direction.DEBIT, "100"), (equity.id, Direction.CREDIT, "100")],
        entry_date=date(2026, 1, 1),
        memo="Legacy opening",
        source_type=JournalEntrySourceType.SYSTEM,
        **await old_anchor(db, test_user.id),
    )
    positions = await list_opening_positions(db, user_id=test_user.id, as_of=date(2026, 1, 31))
    assert len(positions) == 1 and (
        positions[0].account_id,
        positions[0].amount,
        positions[0].journal_entry_id,
    ) == (
        asset.id,
        Decimal("100"),
        entry.id,
    )
    again = await initialize_opening_positions(
        db,
        test_user.id,
        entry_date=date(2026, 1, 1),
        balances={asset.id: Decimal("100")},
        currency="SGD",
        base_currency="SGD",
    )
    assert again.id == entry.id


@pytest.mark.parametrize("case", ["prior_activity", "changed_stock"])
async def test_opening_rejects_a_historical_rewrite(db, test_user, case: str) -> None:
    asset = await make_account(db, test_user.id, "Guarded bank", AccountType.ASSET)
    equity = await make_account(db, test_user.id, "Guarded equity", AccountType.EQUITY, is_system=True, code="3199")
    if case == "changed_stock":
        await make_entry(
            db,
            test_user.id,
            [(asset.id, Direction.DEBIT, "100"), (equity.id, Direction.CREDIT, "100")],
            entry_date=date(2025, 12, 31),
            memo="Previous opening",
            source_type=JournalEntrySourceType.SYSTEM,
            **await old_anchor(db, test_user.id),
        )
    else:
        await submit_system_journal_entry(
            db,
            user_id=test_user.id,
            entry_date=date(2025, 12, 31),
            memo="Previous activity",
            base_currency="SGD",
            lines_data=[
                {"account_id": asset.id, "direction": "DEBIT", "amount": Decimal("100"), "currency": "SGD"},
                {"account_id": equity.id, "direction": "CREDIT", "amount": Decimal("100"), "currency": "SGD"},
            ],
        )
    with pytest.raises(ValidationError):
        await initialize_opening_positions(
            db,
            test_user.id,
            entry_date=date(2026, 1, 1),
            balances={asset.id: Decimal("200")},
            currency="SGD",
            base_currency="SGD",
        )
    assert (
        await db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.user_id == test_user.id)) == 1
    )
