from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.identity.extension.sql import User
from src.pricing.orm.market_data_override import MarketDataOverride
from src.pricing.base.observation import Authority, ObservationSource
from src.pricing.base.subject import PriceableSubject
from src.pricing.extension.repository import SqlObservationRepository
from src.pricing.orm.manual_valuation import ManualValuationSnapshot
from src.pricing.orm.market_data import FxRate, StockPrice

pytestmark = pytest.mark.asyncio


async def _commit(db: AsyncSession, *objs) -> None:
    db.add_all(objs)
    await db.commit()


async def test_security_candidates_combine_sources_and_isolate_users(db: AsyncSession, test_user):
    other = User(email="other-pricing-test@example.com", hashed_password="hashed")
    db.add(other)
    await db.flush()
    await _commit(
        db,
        StockPrice(symbol="AAPL", price=Decimal("180.00"), currency="USD", price_date=date(2026, 6, 1), source="test"),
        MarketDataOverride(
            user_id=test_user.id,
            asset_identifier="AAPL",
            price_date=date(2026, 6, 1),
            price=Decimal("185.50"),
            currency="USD",
        ),
        MarketDataOverride(
            user_id=other.id,
            asset_identifier="TSLA",
            price_date=date(2026, 6, 1),
            price=Decimal("999.00"),
            currency="USD",
        ),
    )
    repo = SqlObservationRepository(db)
    aapl = await repo.candidates(PriceableSubject.security("AAPL"), date(2026, 6, 15), user_id=test_user.id)
    ov = next(o for o in aapl if o.source is ObservationSource.OVERRIDE)
    tsla = PriceableSubject.security("TSLA")
    assert (
        {o.source for o in aapl},
        ov.authority,
        ov.value,
        await repo.candidates(tsla, date(2026, 6, 15), user_id=test_user.id),
        await repo.candidates(tsla, date(2026, 6, 15), user_id=None),
        len(await repo.candidates(tsla, date(2026, 6, 15), user_id=other.id)),
    ) == ({ObservationSource.CRAWLER, ObservationSource.OVERRIDE}, Authority.OVERRIDE, Decimal("185.50"), [], [], 1)
