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


async def test_has_matching_posted_investment_trade_respects_status_direction_and_tenant(
    db: AsyncSession,
    test_user,
) -> None:
    other_user = await UserFactory.create_async(db, email=f"trade-match-other-{uuid4()}@example.invalid")
    trade_date = date(2026, 2, 10)
    posted_buy, _, _ = await JournalEntryFactory.create_balanced_async(
        db,
        test_user.id,
        entry_date=trade_date,
        amount=Decimal("1000.00"),
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.POSTED,
    )
    reconciled_sell, _, _ = await JournalEntryFactory.create_balanced_async(
        db,
        test_user.id,
        entry_date=trade_date,
        amount=Decimal("750.00"),
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.RECONCILED,
    )
    draft_buy, _, _ = await JournalEntryFactory.create_balanced_async(
        db,
        test_user.id,
        entry_date=trade_date,
        amount=Decimal("500.00"),
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.DRAFT,
    )
    other_posted, _, _ = await JournalEntryFactory.create_balanced_async(
        db,
        other_user.id,
        entry_date=trade_date,
        amount=Decimal("300.00"),
        source_type=JournalEntrySourceType.MANUAL,
        status=JournalEntryStatus.POSTED,
    )

    db.add_all(
        [
            InvestmentTransaction(
                user_id=test_user.id,
                journal_entry_id=posted_buy.id,
                transaction_date=trade_date,
                transaction_type=InvestmentTransactionType.BUY,
                asset_identifier="AAPL",
                quantity=Decimal("10"),
                unit_price=Decimal("100"),
                gross_amount=Decimal("1000.00"),
                currency="USD",
                cost_basis=Decimal("1000.00"),
            ),
            InvestmentTransaction(
                user_id=test_user.id,
                journal_entry_id=reconciled_sell.id,
                transaction_date=trade_date,
                transaction_type=InvestmentTransactionType.SELL,
                asset_identifier="MSFT",
                quantity=Decimal("5"),
                unit_price=Decimal("150"),
                gross_amount=Decimal("750.00"),
                currency="USD",
                cost_basis=Decimal("700.00"),
            ),
            InvestmentTransaction(
                user_id=test_user.id,
                journal_entry_id=draft_buy.id,
                transaction_date=trade_date,
                transaction_type=InvestmentTransactionType.BUY,
                asset_identifier="VOO",
                quantity=Decimal("1"),
                unit_price=Decimal("500"),
                gross_amount=Decimal("500.00"),
                currency="USD",
                cost_basis=Decimal("500.00"),
            ),
            InvestmentTransaction(
                user_id=other_user.id,
                journal_entry_id=other_posted.id,
                transaction_date=trade_date,
                transaction_type=InvestmentTransactionType.BUY,
                asset_identifier="QQQ",
                quantity=Decimal("1"),
                unit_price=Decimal("300"),
                gross_amount=Decimal("300.00"),
                currency="USD",
                cost_basis=Decimal("300.00"),
            ),
        ]
    )
    await db.flush()

    assert (
        await has_matching_posted_investment_trade(
            db,
            test_user.id,
            txn_date=trade_date,
            currency="USD",
            direction=TransactionDirection.OUT,
            amount=Decimal("1000.00"),
        )
        is True
    )
    assert (
        await has_matching_posted_investment_trade(
            db,
            test_user.id,
            txn_date=trade_date,
            currency="USD",
            direction=TransactionDirection.IN,
            amount=Decimal("750.00"),
        )
        is True
    )
    # Wrong direction must not match BUY vs IN
    assert (
        await has_matching_posted_investment_trade(
            db,
            test_user.id,
            txn_date=trade_date,
            currency="USD",
            direction=TransactionDirection.IN,
            amount=Decimal("1000.00"),
        )
        is False
    )
    # DRAFT entry must not match
    assert (
        await has_matching_posted_investment_trade(
            db,
            test_user.id,
            txn_date=trade_date,
            currency="USD",
            direction=TransactionDirection.OUT,
            amount=Decimal("500.00"),
        )
        is False
    )
    # Other user's POSTED entry must not match
    assert (
        await has_matching_posted_investment_trade(
            db,
            test_user.id,
            txn_date=trade_date,
            currency="USD",
            direction=TransactionDirection.OUT,
            amount=Decimal("300.00"),
        )
        is False
    )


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
