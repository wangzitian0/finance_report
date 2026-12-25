from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    ValidationError,
    calculate_account_balance,
    create_transfer_in_entry,
    create_transfer_out_entry,
    get_or_create_processing_account,
    post_journal_entry,
)
from src.ledger.base.processing import (
    AUTO_PAIR_THRESHOLD,
    _calculate_pair_confidence,
    _score_amount_match,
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


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("100.00", "100.01", 100.0),
        ("100.00", "100.10", 95.0),
        ("100.00", "101.00", 85.0),
        ("100.00", "105.00", 70.0),
        ("0", "100.00", 0.0),
        ("100.00", "110.00", 90.0),
    ],
)
def test_score_amount_match(a, b, expected) -> None:
    assert _score_amount_match(Decimal(a), Decimal(b)) == expected


@pytest.mark.parametrize(
    ("out_leg", "in_leg", "pairs"),
    [
        # (amount in the SGD base on Processing, amount on the bank account, currency of the bank account)
        (("1000.00", "1000.00", "SGD"), ("999.99", "999.99", "SGD"), False),
        (("1000.00", "1000.00", "SGD"), ("700.00", "700.00", "SGD"), False),
        # USD 1000.00 both ways, the rate moved from 1.35 to 1.36: the same money, the difference is exchange.
        (("1350.00", "1000.00", "USD"), ("1360.00", "1000.00", "USD"), True),
        # One currency to another: 1% apart in the base is a conversion, 30% apart is not.
        (("1000.00", "1000.00", "SGD"), ("990.00", "733.33", "USD"), True),
        (("1000.00", "1000.00", "SGD"), ("700.00", "518.52", "USD"), False),
    ],
)
def test_legs_pair_by_themselves_only_when_the_money_agrees(out_leg, in_leg, pairs) -> None:
    processing = uuid4()

    def leg(memo, direction, base, amount, currency):
        other = Direction.CREDIT if direction == Direction.DEBIT else Direction.DEBIT
        return SimpleNamespace(
            memo=memo,
            entry_date=date(2026, 5, 8),
            lines=[
                SimpleNamespace(account_id=processing, direction=direction, amount=Decimal(base), currency="SGD"),
                SimpleNamespace(account_id=uuid4(), direction=other, amount=Decimal(amount), currency=currency),
            ],
        )

    score, _ = _calculate_pair_confidence(
        leg("Transfer OUT: FAST TRANSFER", Direction.DEBIT, *out_leg),
        leg("Transfer IN: FAST TRANSFER", Direction.CREDIT, *in_leg),
        processing,
        # The strongest description evidence there is, so only the money decides.
        description_scorer=lambda _left, _right: 100.0,
    )

    assert (score >= AUTO_PAIR_THRESHOLD) is pairs, score


@pytest.mark.parametrize(
    ("fn", "amount", "desc", "match"),
    [
        (create_transfer_out_entry, "0", "Test", "Transfer amount must be positive"),
        (create_transfer_out_entry, "-50", "Test", "Transfer amount must be positive"),
        (create_transfer_out_entry, "100", "", "Transfer description must not be empty"),
        (create_transfer_out_entry, "100", "   ", "Transfer description must not be empty"),
        (create_transfer_in_entry, "0", "Test", "Transfer amount must be positive"),
        (create_transfer_in_entry, "100", "", "Transfer description must not be empty"),
    ],
)
async def test_transfer_entry_validation(db: AsyncSession, test_user, fn, amount, desc, match) -> None:
    acct = await make_account(db, test_user.id, "Cash", AccountType.ASSET, code="1001")
    with pytest.raises(ValueError, match=match):
        await fn(db, test_user.id, acct.id, Decimal(amount), date.today(), desc, currency="SGD")
