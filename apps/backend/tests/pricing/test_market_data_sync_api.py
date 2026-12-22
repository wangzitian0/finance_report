from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src import composition
from src.platform import PreconditionFailedError
from src.pricing.extension import market_data
from src.pricing.orm.market_data import FxRate, MarketDataSyncState, StockPrice
from src.routers import pricing as pricing_router, reports as reports_router


async def _coro(v):
    return v


async def test_market_data_status_and_freshness_read_only_boundary(
    client: AsyncClient, db, db_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    obs_at = datetime(2026, 1, 6, tzinfo=UTC)
    db.add_all(
        [
            FxRate(
                base_currency="USD",
                quote_currency="SGD",
                rate=Decimal("1.350000"),
                rate_date=date(2026, 1, 5),
                source="test",
            ),
            StockPrice(
                symbol="IBM", price=Decimal("160.000000"), currency="USD", price_date=date(2026, 1, 5), source="test"
            ),
            MarketDataSyncState(
                kind="fx",
                scope="USD/SGD",
                last_success_at=obs_at,
                last_success_date=date(2026, 1, 5),
                last_observation_date=date(2026, 1, 5),
                created_at=obs_at,
                updated_at=obs_at,
            ),
            MarketDataSyncState(
                kind="stock",
                scope="IBM",
                last_success_at=obs_at,
                last_success_date=date(2026, 1, 5),
                last_observation_date=date(2026, 1, 5),
                created_at=obs_at,
                updated_at=obs_at,
            ),
        ]
    )
    await db.commit()
    status_resp = await client.get("/pricing/market-data/status", params=[("pairs", "USD/SGD"), ("symbols", "IBM")])

    from src.portfolio.orm.portfolio import ManagedPosition
    from tests.conftest import active_guarded_app_transactions

    calls: list[tuple[list[str], list[str], date]] = []
    in_tx_during_fetch: list[bool] = []
    fail_fetch = False

    async def fake_fetch(plan, *, max_concurrency: int = 4):
        in_tx_during_fetch.append(active_guarded_app_transactions() > 0)
        calls.append(
            (
                sorted(item.scope_name for item in plan.fx.items),
                sorted(item.scope_name for item in plan.stock.items),
                plan.fx.end_date,
            )
        )
        if fail_fetch:
            raise RuntimeError("provider unavailable")
        return market_data.FetchedFreshnessSync(
            fx=market_data.FetchedMarketSync(kind="fx", items=()),
            stock=market_data.FetchedMarketSync(kind="stock", items=()),
        )

    monkeypatch.setattr(composition.settings, "market_data_lazy_fetch_enabled", True)
    monkeypatch.setattr(composition, "fetch_planned_freshness", fake_fetch)
    monkeypatch.setattr(
        reports_router,
        "generate_balance_sheet",
        lambda *_a, **_kw: _coro(
            {
                "as_of_date": date(2026, 1, 6),
                "currency": "SGD",
                "assets": [],
                "liabilities": [],
                "equity": [],
                "total_assets": Decimal("0.00"),
                "total_liabilities": Decimal("0.00"),
                "total_equity": Decimal("0.00"),
                "net_income": Decimal("0.00"),
                "unrealized_fx_gain_loss": Decimal("0.00"),
                "net_worth_adjustment_gain_loss": Decimal("0.00"),
                "fx_warnings": [],
                "equation_delta": Decimal("0.00"),
                "is_balanced": True,
            }
        ),
    )
    imp = await client.post(
        "/portfolio/brokerage-imports",
        json={
            "filename": "sync-check.json",
            "payload": {
                "institution": "Sync Broker",
                "statement": {"period_end": "2026-01-06", "currency": "USD"},
                "positions": [{"symbol": "AAPL", "quantity": "1", "market_value": "100.00", "currency": "USD"}],
            },
        },
    )
    calls_after_import = list(calls)
    calls.clear()
    rep = await client.get("/reports/balance-sheet", params={"as_of_date": "2026-01-06"})
    calls_after_report = list(calls)
    fail_fetch = True
    imp_fail = await client.post(
        "/portfolio/brokerage-imports",
        json={
            "filename": "sync-fail.json",
            "payload": {
                "institution": "Sync Broker Fail",
                "statement": {"period_end": "2026-01-06", "currency": "USD"},
                "positions": [{"symbol": "MSFT", "quantity": "2", "market_value": "200.00", "currency": "USD"}],
            },
        },
    )

    async with async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)() as check_db:
        msft_pos = await check_db.scalar(select(ManagedPosition).where(ManagedPosition.asset_identifier == "MSFT"))

    assert (
        (
            status_resp.status_code,
            {(i["kind"], i["scope"]) for i in status_resp.json()},
            all(i["last_success_date"] == "2026-01-05" for i in status_resp.json()),
        ),
        (
            imp.status_code,
            calls_after_import,
            in_tx_during_fetch,
            rep.status_code,
            calls_after_report,
            hasattr(reports_router, "_ensure_report_market_data_fresh"),
        ),
        (imp_fail.status_code, msft_pos is not None),
    ) == (
        (200, {("fx", "USD/SGD"), ("stock", "IBM")}, True),
        (200, [(["USD/SGD"], ["AAPL"], date(2026, 1, 6))], [False, False], 200, [], False),
        (200, True),
    )
