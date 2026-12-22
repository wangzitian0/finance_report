"""Unit and database tests for portfolio trade matching and brokerage delegation (#3328)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit import JournalEntrySourceType
from src.extraction import TransactionDirection
from src.ledger import AccountType, JournalEntryStatus
from src.portfolio.extension.trade_matching import (
    has_matching_posted_investment_trade,
    import_payload_brokerage_positions,
    known_user_asset_identifiers,
)
from src.portfolio.orm.portfolio import InvestmentTransaction, InvestmentTransactionType, ManagedPosition
from tests.factories import AccountFactory, JournalEntryFactory, UserFactory


async def test_known_user_asset_identifiers_filters_owned_assets(
    db: AsyncSession,
    test_user,
) -> None:
    assert await known_user_asset_identifiers(db, test_user.id, ()) == set()

    other_user = await UserFactory.create_async(db, email=f"trade-match-other-{uuid4()}@example.invalid")
    own_account = await AccountFactory.create_async(
        db, user_id=test_user.id, name="Trade Match Custody", type=AccountType.ASSET
    )
    other_account = await AccountFactory.create_async(
        db, user_id=other_user.id, name="Other Custody", type=AccountType.ASSET
    )
    db.add_all(
        [
            ManagedPosition(
                user_id=test_user.id,
                account_id=own_account.id,
                asset_identifier="AAPL",
                quantity=Decimal("10"),
                cost_basis=Decimal("1500.00"),
                acquisition_date=date(2026, 1, 10),
                currency="USD",
            ),
            ManagedPosition(
                user_id=test_user.id,
                account_id=own_account.id,
                asset_identifier="MSFT",
                quantity=Decimal("5"),
                cost_basis=Decimal("2000.00"),
                acquisition_date=date(2026, 1, 12),
                currency="USD",
            ),
            ManagedPosition(
                user_id=other_user.id,
                account_id=other_account.id,
                asset_identifier="NVDA",
                quantity=Decimal("3"),
                cost_basis=Decimal("400.00"),
                acquisition_date=date(2026, 1, 15),
                currency="USD",
            ),
        ]
    )
    await db.flush()

    assert await known_user_asset_identifiers(db, test_user.id, ["AAPL", "NVDA", "GOOG"]) == {"AAPL"}
