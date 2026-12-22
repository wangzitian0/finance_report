from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import BankStatementStatus
from src.extraction.orm.statement_summary import StatementSummary
from src.ledger import (
    AccountType,
    Direction,
    JournalEntryStatus,
    ValidationError,
    account_service,
    get_or_create_processing_account,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalEntry, JournalLine
from src.ledger.extension.account_service import AccountNotFoundError
from src.portfolio.extension.positions import PositionService
from src.schemas.account import AccountCreate, AccountUpdate


async def test_accounts_endpoints(client: AsyncClient, db: AsyncSession, test_user) -> None:
    resp = await client.post("/accounts", json={"name": "Cash", "type": "ASSET", "currency": "SGD"})
    assert resp.status_code == 201, resp.text
    account = resp.json()

    basic = await client.get("/accounts")
    assert basic.status_code == 200 and basic.json()["total"] >= 1
    with_bal = await client.get("/accounts", params={"include_balance": "true"})
    assert with_bal.status_code == 200 and with_bal.json()["items"][0]["balance"] is not None
    assert (await client.get("/accounts", params={"account_type": "ASSET"})).status_code == 200

    updated = await client.put(
        f"/accounts/{account['id']}", json={"name": "Cash Vault", "code": "1001", "description": "Updated"}
    )
    assert updated.status_code == 200 and updated.json()["name"] == "Cash Vault"
    deactivated = await client.put(f"/accounts/{account['id']}", json={"is_active": False})
    assert deactivated.status_code == 200 and deactivated.json()["is_active"] is False
    inactive = await client.get("/accounts", params={"is_active": "false"})
    assert inactive.status_code == 200 and inactive.json()["total"] >= 1
    assert (await client.put(f"/accounts/{uuid4()}", json={"name": "Missing"})).status_code == 404

    del_resp = await client.delete(f"/accounts/{account['id']}")
    assert del_resp.status_code == 204
    assert account["id"] not in {item["id"] for item in (await client.get("/accounts")).json()["items"]}


@pytest.mark.uc("UC-03")
async def test_system_accounts_cannot_be_updated_or_deleted(client: AsyncClient, db: AsyncSession, test_user) -> None:
    sys_account = await get_or_create_processing_account(db, test_user.id, currency="SGD")
    await db.commit()
    with pytest.raises(ValidationError, match="System accounts cannot be modified or deleted"):
        await account_service.update_account(db, test_user.id, sys_account.id, AccountUpdate(name="Renamed System"))
    for resp in (
        await client.put(f"/accounts/{sys_account.id}", json={"name": "Renamed System"}),
        await client.delete(f"/accounts/{sys_account.id}"),
    ):
        assert resp.status_code == 400 and "System accounts cannot be modified or deleted" in resp.json()["detail"]

    inactive_broker = Account(
        user_id=test_user.id,
        name="Moomoo SG",
        type=AccountType.ASSET,
        currency="SGD",
        code="AUTO-ASSET",
        is_active=False,
    )
    db.add(inactive_broker)
    await db.commit()
    resolved = await PositionService()._get_or_create_broker_account(
        db, user_id=test_user.id, broker_name="Moomoo SG", currency="SGD"
    )
    assert resolved.id != inactive_broker.id and resolved.is_active is True
