from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.book import OpenPoint
from src.config import settings


async def aret(val):
    return val


async def aboom(exc):
    raise exc


def fake_open_point() -> OpenPoint:
    return OpenPoint(
        kind="payer",
        says="XK-LTD: SGD 20.00 paid, and no file says what for.",
        href="/audit?tab=needs-you#payers",
    )


def fake_market_data_item() -> SimpleNamespace:
    d = date.today() - timedelta(days=4)
    return SimpleNamespace(
        kind="stock",
        scope="AAPL",
        fresh=False,
        last_success_at=datetime.now(UTC) - timedelta(days=4),
        last_success_date=d,
        last_observation_date=d,
    )


def fake_portfolio_summary() -> SimpleNamespace:
    return SimpleNamespace(
        total_market_value=Decimal("10000.00"),
        total_cost_basis=Decimal("8000.00"),
        total_unrealized_pnl=Decimal("2000.00"),
        total_unrealized_pnl_percent=Decimal("25.00"),
        total_realized_pnl=Decimal("0.00"),
        total_realized_pnl_percent=Decimal("0.00"),
        net_pnl=Decimal("2000.00"),
        net_pnl_percent=Decimal("25.00"),
        holdings_count=1,
        active_positions_count=1,
        disposed_positions_count=0,
        currency="SGD",
    )


@pytest.fixture(autouse=True)
def pin_ai_key_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ai_api_key", "")
