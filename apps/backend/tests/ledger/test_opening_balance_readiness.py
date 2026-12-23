from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.ledger import AccountType
from src.ledger.extension.accounting import get_opening_balance_readiness, initialize_opening_positions
from tests.ledger._ledger_helpers import create_valid_posted_entry, make_account


async def test_readiness_endpoint_returns_status(client: AsyncClient) -> None:
    resp = await client.get("/accounts/opening-balance-readiness")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["needs_opening_balance"], body["has_activity"], body["has_opening_entry"]) == (False, False, False)
