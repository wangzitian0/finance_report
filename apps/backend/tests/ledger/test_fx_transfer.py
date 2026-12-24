from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import (
    AccountType,
    JournalEntryStatus,
    create_transfer_in_entry,
    create_transfer_out_entry,
    find_transfer_pairs,
    get_processing_balance,
    get_unpaired_transfers,
    settle_fx_transfer_pair,
    verify_accounting_equation,
    void_linked_fx_settlement_entries,
)
from src.ledger.orm.account import Account


@pytest.mark.uc("UC-30")
async def test_sequential_fx_transfer_pairing_and_settlement_clears_1199(db: AsyncSession, test_user) -> None:
    uid = test_user.id
    usd_bank = Account(user_id=uid, name="USD Checking", type=AccountType.ASSET, currency="USD")
    sgd_bank = Account(user_id=uid, name="SGD Savings", type=AccountType.ASSET, currency="SGD")
    eur_bank = Account(user_id=uid, name="EUR Vault", type=AccountType.ASSET, currency="EUR")
    db.add_all([usd_bank, sgd_bank, eur_bank])
    await db.flush()

    out_entry = await create_transfer_out_entry(
        db,
        user_id=uid,
        source_account_id=usd_bank.id,
        amount=Decimal("1000.00"),
        txn_date=date(2025, 6, 20),
        description="WIRE TO IBKR",
        currency="USD",
        base_currency="SGD",
        fx_rate=Decimal("1.350000"),
        source_id=uuid4(),
    )
    in_entry = await create_transfer_in_entry(
        db,
        user_id=uid,
        dest_account_id=sgd_bank.id,
        amount=Decimal("1365.00"),
        txn_date=date(2025, 6, 22),
        description="SGD FAST RECEIPT",
        currency="SGD",
        base_currency="SGD",
        source_id=uuid4(),
    )
    assert out_entry.status == JournalEntryStatus.POSTED and in_entry.status == JournalEntryStatus.POSTED

    # Sequential legs within +/- 2 days and <= 3% base-currency spread pair without identical descriptions.
    pairs = await find_transfer_pairs(db, uid, currency="SGD", description_scorer=lambda _a, _b: 0.0, threshold=85)
    assert len(pairs) == 1 and (pairs[0].out_entry.id, pairs[0].in_entry.id) == (out_entry.id, in_entry.id)

    settlement = await settle_fx_transfer_pair(
        db, user_id=uid, out_entry_id=out_entry.id, in_entry_id=in_entry.id, base_currency="SGD"
    )
    assert settlement is not None
    assert (
        await settle_fx_transfer_pair(
            db, user_id=uid, out_entry_id=out_entry.id, in_entry_id=in_entry.id, base_currency="SGD"
        )
        == settlement
    )
    assert await get_processing_balance(db, uid, currency="SGD") == Decimal("0.00")
    assert await get_unpaired_transfers(db, uid, currency="SGD") == []
    assert await verify_accounting_equation(db, user_id=uid, base_currency="SGD") is True

    # Realized FX loss path clears 1199 too and cascades on leg void.
    loss_out = await create_transfer_out_entry(
        db,
        user_id=uid,
        source_account_id=usd_bank.id,
        amount=Decimal("1000.00"),
        txn_date=date(2025, 6, 25),
        description="OUTBOUND USD",
        currency="USD",
        base_currency="SGD",
        fx_rate=Decimal("1.350000"),
        source_id=uuid4(),
    )
    loss_in = await create_transfer_in_entry(
        db,
        user_id=uid,
        dest_account_id=eur_bank.id,
        amount=Decimal("910.00"),
        txn_date=date(2025, 6, 26),
        description="EUR ARRIVAL",
        currency="EUR",
        base_currency="SGD",
        fx_rate=Decimal("1.450000"),
        source_id=uuid4(),
    )
    loss_pairs = await find_transfer_pairs(db, uid, currency="SGD", description_scorer=lambda _a, _b: 0.0, threshold=85)
    assert [(p.out_entry.id, p.in_entry.id) for p in loss_pairs] == [(loss_out.id, loss_in.id)]
    loss_settlement = await settle_fx_transfer_pair(
        db, user_id=uid, out_entry_id=loss_out.id, in_entry_id=loss_in.id, base_currency="SGD"
    )
    assert loss_settlement is not None
    assert await get_processing_balance(db, uid, currency="SGD") == Decimal("0.00")
    assert await verify_accounting_equation(db, user_id=uid, base_currency="SGD") is True

    voided = await void_linked_fx_settlement_entries(
        db,
        user_id=uid,
        voided_entry_ids=(loss_out.id,),
        reason="Test cleanup",
        base_currency="SGD",
    )
    assert voided == 1
