from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import (
    AccountType,
    ProcessingCurrencyConflictError,
    TransferAccountCurrencyMismatchError,
    create_transfer_out_entry,
    get_or_create_processing_account,
)
from tests.ledger._ledger_helpers import make_account


async def test_processing_currency_invariants_and_config_isolation(
    client: AsyncClient, db: AsyncSession, test_user
) -> None:
    uid = test_user.id
    processing = await get_or_create_processing_account(db, uid, currency="SGD")
    assert processing.currency == "SGD"
    await db.commit()
    assert (await client.put("/users/me/settings/base-currency", json={"base_currency": "USD"})).status_code == 200

    usd_cash = await make_account(db, uid, "USD Cash", AccountType.ASSET, "USD", code="1001")
    for transfer_ccy, exc, match in (
        ("USD", ProcessingCurrencyConflictError, "Processing account currency is SGD"),
        ("SGD", TransferAccountCurrencyMismatchError, "Transfer account currency is USD"),
    ):
        with pytest.raises(exc, match=match):
            await create_transfer_out_entry(
                db,
                user_id=uid,
                source_account_id=usd_cash.id,
                amount=Decimal("25.00"),
                txn_date=date.today(),
                description="sweep",
                currency=transfer_ccy,
            )


async def test_usd_transfer_uses_explicit_base(db: AsyncSession, test_user) -> None:
    cash = await make_account(db, test_user.id, "USD Cash", AccountType.ASSET, "USD", code="1001")
    entry = await create_transfer_out_entry(
        db,
        user_id=test_user.id,
        source_account_id=cash.id,
        amount=Decimal("25.00"),
        txn_date=date.today(),
        description="USD sweep",
        currency="USD",
    )
    await db.commit()
    assert entry.status.value == "posted" and {ln.currency for ln in entry.lines} == {"USD"}
