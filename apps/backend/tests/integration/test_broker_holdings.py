"""The holdings of broker files, read over the API: upload, then the balance sheet. Nothing is imported by hand."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import fitz
import pytest
from httpx import AsyncClient

from src.extraction import wait_for_parse_tasks
from src.pricing.orm.market_data import FxRate, StockPrice
from tests._support.fake_llm import install_fake_model
from tests.integration.test_core_journeys_books import model_names_rows as model_names_rows
from tests.integration.test_user_case_journeys import _account, _bank_csv, _get, _say, _upload

MARCH = ("2026-03-01", "2026-03-31")
APRIL = ("2026-04-01", "2026-04-30")
NO_ENTRY = pytest.mark.no_ledger_journey(reason="A list of holdings posts no journal entry.")


def _holding(symbol: str, quantity: str, value: str | None) -> dict[str, Any]:
    return {"symbol": symbol, "quantity": quantity, "market_value": value, "currency": "SGD", "asset_type": "stock"}


def _file(month: tuple[str, str], *holdings: dict[str, Any], number: str | None = "1582", **printed: Any) -> dict:
    start, end = month
    return {
        "institution": "Moomoo",
        "account_last4": number,
        "currency": "SGD",
        "period_start": start,
        "period_end": end,
        "opening_balance": printed.get("opening"),
        "closing_balance": printed.get("closing"),
        "transactions": printed.get("rows", []),
        "positions": list(holdings),
    }


def _row(day: str, text: str, amount: str, direction: str) -> dict[str, Any]:
    return {"date": day, "description": text, "amount": amount, "direction": direction, "currency": "SGD"}


@pytest.fixture
def upload(client: AsyncClient, monkeypatch, model_names_rows):
    """Upload one broker statement, which the fake model reads as ``payload``."""
    model_names_rows(
        {"CASH DIVIDEND": "INVESTMENT_INCOME", "SELL NVDA": "INVESTMENT_TRADE", "BUY AAPL": "INVESTMENT_TRADE"}
    )
    shown: dict[str, Any] = {}

    def reply(content) -> str:
        text = content if isinstance(content, str) else " ".join(part for part in content if isinstance(part, str))
        if "TRANSACTION ROWS EXTRACTION" in text:
            return json.dumps({**shown, "opening_balance": None, "closing_balance": None})
        if "HEADER & BALANCES CHECK ONLY" in text:
            return json.dumps({**shown, "transactions": []})
        return json.dumps(shown)

    install_fake_model(monkeypatch, reply)

    async def send(payload: dict[str, Any]) -> str:
        shown.clear()
        shown.update(payload)
        with fitz.open() as document:
            document.new_page().insert_text((72, 72), f"Statement {json.dumps(payload)[:2000]}")
            content = document.tobytes()
        response = await client.post(
            "/statements",
            files={"file": ("moomoo.pdf", content, "application/pdf")},
            data={"institution": payload["institution"]},
        )
        assert response.status_code == 202, response.text
        await wait_for_parse_tasks()
        return response.json()["id"]

    return send


async def _total(client: AsyncClient, as_of: str = "2026-04-30") -> str:
    sheet = await _get(client, f"/reports/balance-sheet?as_of_date={as_of}&currency=SGD")
    assert sheet["is_balanced"], sheet
    return sheet["total_assets"]


async def _held(client: AsyncClient) -> dict[str, str]:
    items = (await _get(client, "/portfolio/holdings"))["items"]
    return {item["asset_identifier"]: item["market_value"] for item in items}


@NO_ENTRY
@pytest.mark.uc("UC-32")
async def test_a_file_with_holdings_is_in_the_balance_sheet_after_the_upload(client, upload):
    short = _holding("SPY PUT", "-1", "-100.00")
    await upload(_file(MARCH, _holding("NVDA", "50", "6000.00"), _holding("VOO", "20", "10200.00"), short))

    assert await _held(client) == {"NVDA": "6000.00", "VOO": "10200.00", "SPY PUT": "-100.00"}
    assert await _total(client, "2026-03-31") == "16100.00"


@pytest.mark.parametrize("order", [1, -1], ids=["march-first", "april-first"])
async def test_two_months_give_the_same_totals_in_any_order(client, upload, order):
    march = _file(
        MARCH,
        _holding("NVDA", "50", "6000.00"),
        _holding("VOO", "20", "10200.00"),
        opening="10000.00",
        closing="10185.50",
        rows=[_row("2026-03-04", "CASH DIVIDEND", "185.50", "IN")],
    )
    april = _file(
        APRIL,
        _holding("VOO", "20", "10500.00"),
        _holding("AAPL", "10", "2000.00"),
        opening="10185.50",
        closing="14285.50",
        rows=[_row("2026-04-04", "SELL NVDA", "6100.00", "IN"), _row("2026-04-05", "BUY AAPL", "2000.00", "OUT")],
    )
    for payload in [march, april][::order]:
        await upload(payload)

    # Between the lists: the March list, and what was traded since at cost.
    totals = [await _total(client, day) for day in ("2026-03-31", "2026-04-10", "2026-04-30")]
    assert totals == ["26385.50", "26385.50", "26785.50"]
    assert await _held(client) == {"VOO": "10500.00", "AAPL": "2000.00"}
    income = await _get(client, "/reports/income-statement?start_date=2026-03-01&end_date=2026-04-30&currency=SGD")
    assert (income["total_income"], income["total_expenses"]) == ("185.50", "0.00")


@NO_ENTRY
@pytest.mark.parametrize("order", [1, -1], ids=["forward", "backward"])
async def test_two_accounts_at_one_broker_add_up(client, upload, order):
    files = [
        _file(MARCH, _holding("VOO", "10", "5000.00")),
        _file(MARCH, _holding("VOO", "4", "2000.00"), _holding("AAPL", "1", "200.00"), number="7777"),
        _file(APRIL, _holding("VOO", "10", "5200.00")),
        _file(APRIL, _holding("AAPL", "1", "210.00"), number="7777"),
    ]
    for payload in files[::order]:
        await upload(payload)

    assert (await _total(client, "2026-03-31"), await _total(client)) == ("7200.00", "5410.00")


@NO_ENTRY
@pytest.mark.parametrize("unnumbered", [MARCH, APRIL], ids=["march", "april"])
async def test_a_list_without_the_account_number_is_not_a_second_account(client, upload, unnumbered):
    for month, value in ((MARCH, "5000.00"), (APRIL, "5100.00")):
        number = None if month == unnumbered else "1582"
        await upload(_file(month, _holding("VOO", "10", value), number=number))

    assert await _total(client) == "5100.00"


@NO_ENTRY
@pytest.mark.parametrize(
    ("priced_on", "price", "worth"),
    [
        (date(2026, 3, 31), "520.00", "5000.00"),
        (date(2026, 3, 15), "400.00", "5000.00"),
        (date(2026, 4, 15), "520.00", "5200.00"),
    ],
    ids=["same-day-the-list", "older-the-list", "newer-the-provider"],
)
async def test_a_holding_is_worth_the_newest_price_and_the_list_wins_its_day(
    client, upload, db, priced_on, price, worth
):
    db.add(StockPrice(symbol="VOO", price=Decimal(price), currency="SGD", price_date=priced_on, source="test"))
    await db.commit()
    await upload(_file(MARCH, _holding("VOO", "10", "5000.00")))

    day = "2026-04-30"
    assert await _total(client, day) == worth
    assert await _held(client) == {"VOO": worth}
    [dated] = (await _get(client, f"/portfolio/holdings?as_of_date={day}"))["items"]
    series = await _get(client, f"/reports/net-worth/timeseries?from={day}&to={day}&granularity=daily&currency=SGD")
    [of_kind] = await _get(client, f"/portfolio/allocation/asset-class?as_of_date={day}")
    assert (dated["market_value"], series["points"][0]["total_assets"], of_kind["value"]) == (worth, worth, worth)


@NO_ENTRY
async def test_a_holding_is_priced_by_the_list_of_its_own_account(client, upload, db):
    """Two brokers hold one symbol: the later list, in USD, states no price for the other broker's holding."""
    db.add(StockPrice(symbol="VOO", price=Decimal("500.00"), currency="SGD", price_date=date(2026, 3, 15), source="t"))
    db.add(
        FxRate(base_currency="USD", quote_currency="SGD", rate=Decimal("1.35"), rate_date=date(2026, 3, 1), source="t")
    )
    await db.commit()
    await upload(_file(MARCH, _holding("VOO", "10", "5000.00")))
    other = _file(APRIL, {**_holding("VOO", "10", "3800.00"), "currency": "USD"}, number="9999")
    await upload({**other, "institution": "Futu", "currency": "USD"})

    day = "2026-04-30"
    today = (await _get(client, "/portfolio/holdings"))["items"]
    dated = (await _get(client, f"/portfolio/holdings?as_of_date={day}"))["items"]
    series = await _get(client, f"/reports/net-worth/timeseries?from={day}&to={day}&granularity=daily&currency=SGD")

    assert sorted(item["market_value"] for item in today) == ["5000.00", "5130.00"]
    assert sorted(item["market_value"] for item in dated) == ["5000.00", "5130.00"]
    assert (await _total(client, day), series["points"][0]["total_assets"]) == ("10130.00", "10130.00")


@NO_ENTRY
async def test_delete_takes_the_holdings_of_the_file_away(client, upload):
    march = await upload(_file(MARCH, _holding("NVDA", "50", "6000.00")))
    april = await upload(_file(APRIL, _holding("VOO", "20", "10500.00")))

    assert (await client.delete(f"/statements/{april}")).status_code == 204
    assert (await _held(client), await _total(client)) == ({"NVDA": "6000.00"}, "6000.00")
    assert (await client.delete(f"/statements/{march}")).status_code == 204
    assert (await _held(client), await _total(client)) == ({}, "0.00")


@NO_ENTRY
async def test_a_holding_that_cannot_be_stored_is_named_and_the_others_are_held(client, upload):
    statement = await upload(_file(MARCH, _holding("NVDA", "50", None), _holding("VOO", "20", "10200.00")))

    # What can be stored is held. The file says what was left out.
    assert await _held(client) == {"VOO": "10200.00"}
    review = await _get(client, f"/statements/{statement}")
    assert "'NVDA' was left out" in review["validation_error"]


async def test_a_broker_file_whose_rows_do_not_lead_to_its_printed_closing_is_booked(client, upload):
    rows = [_row("2026-03-04", "CASH DIVIDEND", "185.50", "IN")]
    holding = _holding("VOO", "20", "10200.00")
    statement = await upload(_file(MARCH, holding, opening="10000.00", closing="10500.00", rows=rows))
    review = await _get(client, f"/statements/{statement}")

    assert review["status"] == "approved"
    # The holdings and the row are in. No printed balance is.
    assert (await _held(client), await _total(client)) == ({"VOO": "10200.00"}, "10385.50")
    assert "do not add up to it" in review["validation_error"]


@NO_ENTRY
@pytest.mark.parametrize(
    ("printed", "why"),
    [
        ({"opening": "9000.00", "closing": "10200.00"}, "total of the holdings"),
        ({"closing": "10500.00"}, "both an opening and a closing"),
    ],
    ids=["total-of-the-holdings", "one-balance"],
)
async def test_a_file_with_another_refused_balance_approves_itself(client, upload, printed, why):
    statement = await upload(_file(MARCH, _holding("VOO", "20", "10200.00"), **printed))

    assert (await _held(client), await _total(client)) == ({"VOO": "10200.00"}, "10200.00")
    assert why in (await _get(client, f"/statements/{statement}"))["validation_error"]


async def test_a_typed_trade_on_the_brokers_account_does_not_disappear_with_the_next_list(client, upload):
    await upload(_file(MARCH, _holding("VOO", "10", "5000.00")))
    accounts = (await _get(client, "/accounts"))["items"]
    securities = next(account for account in accounts if account["name"] == "Moomoo")
    trade = {"side": "BUY", "transaction_date": "2026-04-10", "asset_identifier": "NVDA", "currency": "SGD"}
    typed = await client.post(
        "/portfolio/trades",
        json={**trade, "quantity": "10", "unit_price": "100.00", "investment_account_id": securities["id"]},
    )
    assert typed.status_code == 201, typed.text

    await upload(_file(APRIL, _holding("AAPL", "1", "1000.00")))

    assert await _held(client) == {"AAPL": "1000.00", "NVDA": "1000.00"}
    # AAPL and NVDA, less the 1000 paid for NVDA.
    assert await _total(client) == "1000.00"


async def test_only_the_currency_whose_figures_are_cash_is_booked_as_cash(client, upload, db):
    db.add(
        FxRate(
            base_currency="USD",
            quote_currency="SGD",
            rate=Decimal("1.350000"),
            rate_date=date(2026, 3, 1),
            source="test",
        )
    )
    await db.commit()
    american = {**_holding("VOO", "1", "500.00"), "currency": "USD"}
    printed = _file(MARCH, _holding("NVDA", "50", "5000.00"), american, opening="5000.00", closing="5000.00")
    # SGD prints the total of its holdings. USD prints cash.
    printed["balances"] = [
        {"currency": "SGD", "opening": "5000.00", "closing": "5000.00"},
        {"currency": "USD", "opening": "100.00", "closing": "100.00"},
    ]
    await upload(printed)

    # 5000 SGD of shares, and 500 USD of shares and 100 USD of cash at 1.35.
    assert await _total(client, "2026-03-31") == "5810.00"


@pytest.mark.parametrize("order", [1, -1], ids=["march-first", "april-first"])
@pytest.mark.parametrize("bought", [None, "AAPL"], ids=["no-new-asset", "a-new-asset"])
async def test_a_renamed_securities_account_stays_the_brokers(client, upload, order, bought):
    listed = [_holding("VOO", "20", "10500.00")]
    rows = [_row("2026-04-04", "SELL NVDA", "6100.00", "IN")]
    if bought:
        listed.append(_holding(bought, "10", "2000.00"))
        rows.append(_row("2026-04-05", f"BUY {bought}", "2000.00", "OUT"))
    march = _file(
        MARCH,
        _holding("NVDA", "50", "6000.00"),
        _holding("VOO", "20", "10200.00"),
        opening="10000.00",
        closing="10000.00",
    )
    april = _file(APRIL, *listed, opening="10000.00", closing="14100.00" if bought else "16100.00", rows=rows)
    first, second = [march, april][::order]

    await upload(first)
    [securities] = [of for of in (await _get(client, "/accounts"))["items"] if of["code"] == "AUTO-ASSET"]
    renamed = await client.put(f"/accounts/{securities['id']}", json={"name": "My shares"})
    assert renamed.status_code == 200, renamed.text
    await upload(second)

    assert await _total(client) == "26600.00"
    accounts = (await _get(client, "/accounts"))["items"]
    assert [of["name"] for of in accounts if of["code"] == "AUTO-ASSET"] == ["My shares"]


@pytest.mark.uc("UC-32")
async def test_an_account_that_the_program_made_has_no_line_at_zero(client, upload):
    """The securities account, the money under way and the accounts outside are made by the program."""
    await upload(_file(MARCH, _holding("VOO", "20", "10200.00"), opening="0.00", closing="0.00"))
    await _account(client, "Cash tin", "ASSET")
    await _account(client, "My own money", "EQUITY")
    # An own transfer that arrives two days later: under way, and outside until the second file is there.
    for name, opening, closing, day, out, into in [
        ("DBS Current", "5000.00", "4000.00", "2026-03-08", "1000.00", ""),
        ("DBS Savings", "0.00", "1000.00", "2026-03-10", "", "1000.00"),
    ]:
        bank = await _account(client, name, "ASSET")
        export = _bank_csv("2026-03-01", "2026-03-31", opening, closing, [(day, "FAST TRANSFER", out, into)])
        statement = await _upload(client, f"{name}.csv", export, "DBS", account_id=bank)
        await _say(client, statement, "FAST TRANSFER", "TRANSFER")

    sheet = await _get(client, "/reports/balance-sheet?as_of_date=2026-03-31&currency=SGD")

    lines = {side: [(line["name"], line["amount"]) for line in sheet[side]] for side in ("assets", "equity")}
    assert lines == {
        "assets": [
            ("Cash tin", "0.00"),
            ("DBS Current", "4000.00"),
            ("DBS Savings", "1000.00"),
            ("Moomoo ••1582", "0.00"),  # the cash of the broker, which its statement prints
            ("Moomoo market valuation adjustment", "10200.00"),
        ],
        "equity": [("My own money", "0.00"), ("Opening Balance Equity", "5000.00")],
    }
    assert (sheet["total_assets"], sheet["is_balanced"]) == ("15200.00", True)


async def test_an_asset_account_is_in_the_allocation_row_of_what_it_holds(client):
    """Cash is what was said to be cash, what a statement is of, or what reads as cash. A flat is none of these."""
    accounts = {}
    for name, nature in (
        ("Condo at Tembusu", None),
        ("Rented flat", "investment_property"),
        ("Cash tin", None),
        ("Everyday", None),
    ):
        body = {"name": name, "type": "ASSET", "currency": "SGD", "nature": nature}
        created = await client.post("/accounts", json=body)
        assert created.status_code == 201, created.text
        accounts[name] = created.json()["id"]
    # "Everyday" reads as nothing: its statement says that it is cash.
    export = _bank_csv("2026-03-01", "2026-03-31", "1000.00", "1500.00", [("2026-03-05", "PAY", "", "500.00")])
    await _upload(client, "everyday.csv", export, "DBS", account_id=accounts["Everyday"])
    opening = {accounts["Condo at Tembusu"]: "450000", accounts["Rented flat"]: "200000", accounts["Cash tin"]: "300"}
    opened = await client.post("/accounts/opening-balances", json={"entry_date": "2026-03-01", "balances": opening})
    assert opened.status_code in (200, 201), opened.text

    alloc = (await client.get("/reports/net-worth/allocation?as_of_date=2026-03-31&currency=SGD")).json()

    rows = {
        r["asset_class"]: (Decimal(r["value"]), {line["label"] for line in r["source_lines"]}) for r in alloc["rows"]
    }
    assert rows == {
        "cash": (Decimal("1800.00"), {"Cash tin", "Everyday"}),
        "other": (Decimal("450000.00"), {"Condo at Tembusu"}),
        "real_estate": (Decimal("200000.00"), {"Rented flat"}),
    }
    assert Decimal(alloc["total_assets"]) == Decimal("651800.00")
