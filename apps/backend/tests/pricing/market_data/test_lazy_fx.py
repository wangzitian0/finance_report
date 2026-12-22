from datetime import date
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.pricing import get_exchange_rate
from src.pricing.extension import market_data
from src.pricing.orm.market_data import FxRate


async def test_lazy_fx_skips_yahoo_http_inside_open_transaction_and_releases_when_idle(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outbound Yahoo FX HTTP must never execute while a DB transaction is open."""
    from src.pricing.base.errors import NoObservationError

    d30 = date(2025, 6, 30)
    monkeypatch.setattr(settings, "market_data_lazy_fetch_enabled", True)

    yahoo_in_tx: list[bool] = []

    async def spy_yahoo(base: str, quote: str, req_date: date):
        yahoo_in_tx.append(db.in_transaction())
        return market_data.FxRateObservation(base, quote, Decimal("0.173077"), req_date, "yahoo_finance")

    monkeypatch.setattr(market_data._providers, "_fetch_yahoo_or_derived_fx_rate", spy_yahoo)

    # 1. Standalone call (no caller transaction) rolls back its read query before calling Yahoo.
    await db.rollback()
    assert db.in_transaction() is False
    rate = await get_exchange_rate(db, "HKD", "SGD", d30, lazy_load=True)
    assert rate == Decimal("0.173077")
    assert yahoo_in_tx == [False]
    await db.rollback()

    # 2. Inside an active caller transaction, outbound Yahoo HTTP is blocked (even with lazy_load=True).
    yahoo_in_tx.clear()
    await db.execute(select(FxRate).limit(1))
    assert db.in_transaction() is True
    with pytest.raises(NoObservationError):
        await get_exchange_rate(db, "JPY", "SGD", d30, lazy_load=True)
    assert yahoo_in_tx == []
    assert await market_data.resolve_missing_fx_rate(db, "JPY", "SGD", d30) is None
    assert yahoo_in_tx == []
