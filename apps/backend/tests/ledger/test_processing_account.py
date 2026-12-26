from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    ValidationError,
    calculate_account_balance,
    get_or_create_processing_account,
    post_journal_entry,
)
from src.ledger.extension.account_service import list_accounts
from tests.factories import UserFactory
from tests.ledger._ledger_helpers import make_account, make_entry


async def test_processing_account_creation_and_isolation(db: AsyncSession, test_user) -> None:
    uid = test_user.id
    p1 = await get_or_create_processing_account(db, uid, currency="SGD")
    p2 = await get_or_create_processing_account(db, uid, currency="SGD")
    assert (p1.id, p1.name, p1.code, p1.type, p1.is_system, p1.currency) == (
        p2.id,
        "Processing",
        "1199",
        AccountType.ASSET,
        True,
        "SGD",
    )
    await make_account(db, uid, "Cash", AccountType.ASSET, code="1001", is_system=False)
    accounts, total = await list_accounts(db, uid)
    assert total == 1 and accounts[0].name == "Cash" and all(not a.is_system for a in accounts)

    other_id = (await UserFactory.create_async(db)).id
    p_other = await get_or_create_processing_account(db, other_id, currency="SGD")
    assert p_other.user_id == other_id and p_other.id != p1.id


async def test_processing_account_transfers_and_equation(db: AsyncSession, test_user) -> None:
    uid = test_user.id
    cash = await make_account(db, uid, "Cash", AccountType.ASSET, code="1001")
    checking = await make_account(db, uid, "Checking", AccountType.ASSET, code="1002")
    equity = await make_account(db, uid, "Equity", AccountType.EQUITY, code="3001")
    processing = await get_or_create_processing_account(db, uid, currency="SGD")

    await make_entry(db, uid, [(cash.id, Direction.DEBIT, "500.00"), (equity.id, Direction.CREDIT, "500.00")])
    await make_entry(db, uid, [(processing.id, Direction.DEBIT, "200.00"), (cash.id, Direction.CREDIT, "200.00")])
    assert await calculate_account_balance(db, processing.id, uid) == Decimal("200.00")

    await make_entry(db, uid, [(checking.id, Direction.DEBIT, "200.00"), (processing.id, Direction.CREDIT, "200.00")])
    cash_b, proc_b, chk_b, eq_b = [
        await calculate_account_balance(db, acc.id, uid) for acc in (cash, processing, checking, equity)
    ]
    assert (proc_b, cash_b, chk_b, cash_b + proc_b + chk_b, eq_b) == (
        Decimal("0.00"),
        Decimal("300.00"),
        Decimal("200.00"),
        Decimal("500.00"),
        Decimal("500.00"),
    )


@pytest.mark.parametrize(
    ("source_type", "should_fail"),
    [(JournalEntrySourceType.MANUAL, True), (JournalEntrySourceType.SYSTEM, False)],
)
async def test_processing_account_posting_authority(
    db: AsyncSession, test_user, source_type, should_fail: bool
) -> None:
    uid = test_user.id
    processing = await get_or_create_processing_account(db, uid, currency="SGD")
    cash = await make_account(db, uid, "Cash", AccountType.ASSET, code="1001")
    entry = await make_entry(
        db,
        uid,
        [(processing.id, Direction.DEBIT, "100.00"), (cash.id, Direction.CREDIT, "100.00")],
        status=JournalEntryStatus.DRAFT,
        source_type=source_type,
    )
    if should_fail:
        with pytest.raises(ValidationError, match="System accounts.*system-generated"):
            await post_journal_entry(db, entry.id, uid)
    else:
        assert (await post_journal_entry(db, entry.id, uid)).status == JournalEntryStatus.POSTED
