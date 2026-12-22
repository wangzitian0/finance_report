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


async def test_fetch_yahoo_fx_rate_http_and_parse_selection(monkeypatch) -> None:
    calls = []
    payload = {
        "chart": {
            "result": [
                {
                    "timestamp": [market_data._date_to_epoch(date(2025, 6, 29))],
                    "indicators": {"quote": [{"close": [0.173077]}]},
                }
            ]
        }
    }

    def make_client(fail: bool):
        class _Client:
            def __init__(self, *, timeout, headers, **_kwargs):
                self.timeout, self.headers = timeout, headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def get(self, url, params):
                if fail:
                    raise httpx.ConnectError("offline", request=httpx.Request("GET", url))
                calls.append((self.timeout, self.headers, url, params))
                return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

        return _Client

    monkeypatch.setattr(httpx, "AsyncClient", make_client(False))
    ok = await market_data._fetch_yahoo_fx_rate("HKD", "SGD", date(2025, 6, 30))
    monkeypatch.setattr(httpx, "AsyncClient", make_client(True))
    err = await market_data._fetch_yahoo_fx_rate("HKD", "SGD", date(2025, 6, 30))
    rows = market_data._parse_yahoo_fx_response_series(
        {
            "chart": {
                "result": [
                    {
                        "timestamp": [
                            market_data._date_to_epoch(date(2025, 6, 28)),
                            market_data._date_to_epoch(date(2025, 6, 29)),
                            market_data._date_to_epoch(date(2025, 7, 1)),
                        ],
                        "indicators": {"quote": [{"close": [None, 0.1730774, 0.2]}]},
                    }
                ]
            }
        },
        "HKD",
        "SGD",
        date.min,
        date(2025, 6, 30),
    )
    assert (
        ok,
        (calls[0][0], calls[0][1].get("User-Agent"), calls[0][2], calls[0][3]),
        err,
        max(rows, key=lambda item: item.rate_date, default=None),
        market_data._parse_yahoo_fx_response_series({}, "HKD", "SGD", date.min, date(2025, 6, 30)),
        market_data._parse_yahoo_fx_response_series(
            {
                "chart": {
                    "result": [
                        {
                            "timestamp": [market_data._date_to_epoch(date(2025, 7, 1))],
                            "indicators": {"quote": [{"close": [0.2]}]},
                        }
                    ]
                }
            },
            "HKD",
            "SGD",
            date.min,
            date(2025, 6, 30),
        ),
    ) == (
        market_data.FxRateObservation("HKD", "SGD", Decimal("0.173077"), date(2025, 6, 29), "yahoo_finance"),
        (
            httpx.Timeout(
                settings.market_data_yahoo_timeout_seconds,
                connect=settings.market_data_yahoo_timeout_seconds,
            ),
            "finance-report-audit/1.0",
            "https://query1.finance.yahoo.com/v8/finance/chart/HKDSGD=X",
            calls[0][3],
        ),
        None,
        market_data.FxRateObservation("HKD", "SGD", Decimal("0.173077"), date(2025, 6, 29), "yahoo_finance"),
        [],
        [],
    )
    assert calls[0][3]["interval"] == "1d"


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
