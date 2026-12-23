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


@pytest.mark.no_db
async def test_import_payload_brokerage_positions_flushes_and_serializes_result() -> None:
    @dataclass
    class _FakeResult:
        parsed_positions: int
        created_atomic_positions: int

    class _FakeDb:
        def __init__(self) -> None:
            self.flushed = False

        async def flush(self) -> None:
            self.flushed = True

    class _FakeService:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def import_positions(self, db, **kwargs):
            self.calls.append({"db": db, **kwargs})
            return _FakeResult(parsed_positions=2, created_atomic_positions=2)

    fake_db = _FakeDb()
    fake_service = _FakeService()
    uid = uuid4()
    out = await import_payload_brokerage_positions(
        fake_db,  # type: ignore[arg-type]
        user_id=uid,
        payload={"positions": [{"symbol": "AAPL"}]},
        filename="moomoo.pdf",
        source_document_id="doc-1",
        import_service=fake_service,
    )
    assert out == {"parsed_positions": 2, "created_atomic_positions": 2}
    assert fake_db.flushed is True
    assert len(fake_service.calls) == 1 and fake_service.calls[0]["user_id"] == uid
