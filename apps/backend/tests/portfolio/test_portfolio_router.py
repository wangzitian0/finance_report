from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.audit import JournalEntrySourceType
from src.extraction import TransactionDirection
from src.extraction.orm.layer2 import AtomicPosition, AtomicTransaction
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.ledger.orm.journal import Direction, JournalEntry, JournalEntryStatus
from src.portfolio import AssetNotFoundError, InvestmentTransactionType
from src.portfolio.orm.portfolio import DividendIncome, InvestmentTransaction
from src.portfolio.orm.portfolio import CostBasisMethod, ManagedPosition, PositionStatus
from src.pricing.orm.market_data import FxRate, StockPrice
from src.routers import portfolio as portfolio_router
from src.schemas.portfolio import HoldingResponse
from tests._support.portfolio_fixtures import _make_atomic_position, _make_managed_position
from tests.ledger._ledger_helpers import create_valid_posted_entry


def _make_buy(position: ManagedPosition, *, quantity: Decimal, cost: Decimal) -> InvestmentTransaction:
    """Return the BUY row that supports the cost of ``position`` at a past date (#2920)."""
    return InvestmentTransaction(
        user_id=position.user_id,
        position_id=position.id,
        transaction_date=position.acquisition_date,
        transaction_type=InvestmentTransactionType.BUY,
        asset_identifier=position.asset_identifier,
        quantity=quantity,
        unit_price=cost / quantity,
        gross_amount=cost,
        fees=Decimal("0.00"),
        currency=position.currency,
        cost_basis=cost,
        realized_pnl=Decimal("0.00"),
        cost_basis_method=CostBasisMethod.FIFO,
    )


async def _commit(db: AsyncSession, *objs) -> None:
    db.add_all(objs)
    await db.commit()


@pytest.fixture
async def investment_account(db: AsyncSession, test_user):
    account = Account(user_id=test_user.id, name="Investment Account", type=AccountType.ASSET, currency="SGD")
    await _commit(db, account)
    return account


@pytest.fixture
async def portfolio_with_data(db: AsyncSession, test_user, investment_account):
    deposit = AtomicTransaction(
        user_id=test_user.id,
        txn_date=date.today() - timedelta(days=60),
        amount=Decimal("10000.00"),
        currency="SGD",
        direction=TransactionDirection.IN,
        description="Test deposit for portfolio",
        source_documents={},
        dedup_hash="test_deposit",
    )
    position = _make_managed_position(test_user.id, investment_account.id, "AAPL")
    atomic = _make_atomic_position(
        test_user.id,
        "AAPL",
        sector="Technology",
        geography="US",
        asset_type="stock",
        dedup_hash="aapl_test",
        source_documents={
            "documents": [
                {"doc_id": "brokerage-doc-aapl", "doc_type": "brokerage_statement", "broker": "Investment Account"}
            ]
        },
    )
    await _commit(db, deposit, position, atomic)
    return {"position": position, "atomic": atomic, "account": investment_account}


@pytest.mark.uc("UC-39")
async def test_get_investment_performance_report_schedule(
    client: AsyncClient, db: AsyncSession, test_user, portfolio_with_data
):
    pos = portfolio_with_data["position"]
    source_id = uuid4()
    je = await create_valid_posted_entry(
        db,
        test_user.id,
        entry_date=date.today() - timedelta(days=5),
        memo="Realized investment sale",
        source_type=JournalEntrySourceType.AUTO_PARSED,
    )
    await _commit(
        db,
        DividendIncome(
            user_id=test_user.id,
            position_id=pos.id,
            payment_date=date.today() - timedelta(days=10),
            amount=Decimal("42.50"),
            currency="SGD",
        ),
        _make_buy(pos, quantity=Decimal("105"), cost=Decimal("10500.00")),
        InvestmentTransaction(
            user_id=test_user.id,
            position_id=pos.id,
            transaction_date=date.today() - timedelta(days=5),
            transaction_type=InvestmentTransactionType.SELL,
            asset_identifier="AAPL",
            quantity=Decimal("5"),
            unit_price=Decimal("130.00"),
            gross_amount=Decimal("650.00"),
            fees=Decimal("1.00"),
            currency="SGD",
            cost_basis=Decimal("500.00"),
            realized_pnl=Decimal("149.00"),
            cost_basis_method=CostBasisMethod.FIFO,
            journal_entry_id=je.id,
            source_id=source_id,
        ),
    )
    period_start, as_of = (date.today() - timedelta(days=90)).isoformat(), date.today().isoformat()
    resp = await client.get(
        f"/portfolio/performance/report-schedule?period_start={period_start}&period_end={as_of}&as_of_date={as_of}&currency=SGD"
    )
    data = resp.json()
    assert (
        resp.status_code,
        data["period_start"],
        data["period_end"],
        data["as_of_date"],
        data["currency"],
        data["realized_pnl"],
        data["dividend_income"],
        data["unrealized_pnl"],
        (
            data["holdings"][0]["asset_identifier"],
            data["holdings"][0]["realized_pnl"],
            data["holdings"][0]["dividend_income"],
        ),
        bool(data["allocation"]),
        data["data_freshness"]["latest_price_date"],
        bool(data["notes"]),
    ) == (
        200,
        period_start,
        as_of,
        as_of,
        "SGD",
        "149.00",
        "42.50",
        "2000.00",
        ("AAPL", "149.00", "42.50"),
        True,
        as_of,
        True,
    )
    assert all(
        k in data and (data[k] is None or isinstance(data[k], str))
        for k in ("xirr", "time_weighted_return", "money_weighted_return", "dividend_yield")
    )
    assert set(data["source_links"]) >= {
        "brokerage_statement:brokerage-doc-aapl",
        f"investment_transaction_source:{source_id}",
        f"journal_entry:{je.id}",
        "report_section:investment_performance",
    }
    assert any(link.startswith("price_source:atomic_position:AAPL:") for link in data["source_links"])
    assert (
        any("TWR unavailable" in n for n in data["notes"])
        if data["time_weighted_return"] is None
        else Decimal(data["time_weighted_return"]).is_finite()
    )


async def test_investment_performance_schedule_converts_mixed_currency_amounts(
    client: AsyncClient, db: AsyncSession, test_user, investment_account
):
    p_start, sell_d, div_d, as_of = date(2026, 1, 1), date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 20)
    pos = _make_managed_position(
        test_user.id,
        investment_account.id,
        "USD-STOCK",
        quantity=Decimal("10"),
        cost_basis=Decimal("1000.00"),
        currency="USD",
        acquisition_date=p_start,
    )
    db.add(pos)
    await db.flush()
    await _commit(
        db,
        *[
            FxRate(base_currency="USD", quote_currency="SGD", rate=Decimal("1.500000"), rate_date=d, source="test")
            for d in (p_start, sell_d, div_d, as_of)
        ],
        _make_atomic_position(
            test_user.id,
            "USD-STOCK",
            broker="Test Broker",
            quantity=Decimal("10"),
            market_value=Decimal("1200.00"),
            currency="USD",
            snapshot_date=as_of,
            dedup_hash="usd_stock_schedule_snapshot",
        ),
        _make_buy(pos, quantity=Decimal("11"), cost=Decimal("1020.00")),
        InvestmentTransaction(
            user_id=test_user.id,
            position_id=pos.id,
            transaction_date=sell_d,
            transaction_type=InvestmentTransactionType.SELL,
            asset_identifier="USD-STOCK",
            quantity=Decimal("1"),
            unit_price=Decimal("120.00"),
            gross_amount=Decimal("120.00"),
            fees=Decimal("0.00"),
            currency="USD",
            cost_basis=Decimal("20.00"),
            realized_pnl=Decimal("100.00"),
            cost_basis_method=CostBasisMethod.FIFO,
        ),
        DividendIncome(
            user_id=test_user.id, position_id=pos.id, payment_date=div_d, amount=Decimal("10.00"), currency="USD"
        ),
    )
    resp = await client.get(
        f"/portfolio/performance/report-schedule?period_start={p_start}&period_end={as_of}&as_of_date={as_of}&currency=SGD"
    )
    data = resp.json()
    h = data["holdings"][0]
    assert (
        resp.status_code,
        data["currency"],
        data["realized_pnl"],
        data["dividend_income"],
        data["unrealized_pnl"],
        (h["currency"], h["cost_basis"], h["market_value"], h["unrealized_pnl"], h["realized_pnl"]),
    ) == (
        200,
        "SGD",
        "150.00",
        "15.00",
        "300.00",
        ("SGD", "1500.00", "1800.00", "300.00", "150.00"),
    )


async def test_report_schedule_marks_stale_when_any_holding_price_is_stale(
    client: AsyncClient, db: AsyncSession, test_user, investment_account, portfolio_with_data
):
    stale_date = date.today() - timedelta(days=7)
    await _commit(
        db,
        _make_managed_position(
            test_user.id,
            investment_account.id,
            "MSFT",
            quantity=Decimal("10"),
            cost_basis=Decimal("2500.00"),
            acquisition_date=stale_date,
        ),
        _make_atomic_position(
            test_user.id,
            "MSFT",
            broker="Stale Broker",
            quantity=Decimal("10"),
            market_value=Decimal("2700.00"),
            snapshot_date=stale_date,
            sector="Technology",
            geography="US",
            asset_type="stock",
            dedup_hash="msft_stale_snapshot",
            source_documents=[{"doc_id": "brokerage-doc-msft", "doc_type": "brokerage_statement"}],
        ),
    )
    as_of = date.today().isoformat()
    resp = await client.get(
        f"/portfolio/performance/report-schedule?period_start={date.today().replace(month=1, day=1).isoformat()}&period_end={as_of}&as_of_date={as_of}&currency=SGD"
    )
    freshness = resp.json()["data_freshness"]
    assert (resp.status_code, freshness["stale"], freshness["stale_holdings"]) == (200, True, ["MSFT"])


async def test_report_schedule_uses_manual_override_after_period_end(
    client: AsyncClient, db: AsyncSession, test_user, investment_account
):
    p_start, p_end, ov_date = date(2026, 5, 2), date(2026, 5, 19), date(2026, 5, 31)
    await _commit(
        db,
        _make_managed_position(
            test_user.id,
            investment_account.id,
            "FULLERTON_SGD_MMF",
            cost_basis=Decimal("1000.00"),
            acquisition_date=p_start,
        ),
        _make_atomic_position(
            test_user.id,
            "FULLERTON_SGD_MMF",
            broker="Moomoo",
            market_value=Decimal("1250.00"),
            snapshot_date=ov_date,
            sector="Cash",
            geography="SG",
            asset_type="mutual_fund",
            dedup_hash="fullerton_future_snapshot",
            source_documents=[{"doc_id": "brokerage-doc-fullerton", "doc_type": "brokerage_statement"}],
        ),
    )
    price_resp = await client.post(
        "/pricing/price-overrides",
        json={
            "updates": [
                {
                    "asset_identifier": "FULLERTON_SGD_MMF",
                    "price": "12.50",
                    "currency": "SGD",
                    "price_date": ov_date.isoformat(),
                }
            ]
        },
    )
    resp = await client.get(
        f"/portfolio/performance/report-schedule?period_start={p_start.isoformat()}&period_end={p_end.isoformat()}&as_of_date={p_end.isoformat()}&currency=SGD"
    )
    data = resp.json()
    assert (
        price_resp.status_code,
        price_resp.json()["updated_count"],
        resp.status_code,
        data["holdings"][0]["asset_identifier"],
        data["holdings"][0]["market_value"],
        {row["dimension"] for row in data["allocation"]},
        data["data_freshness"]["latest_price_date"],
        data["data_freshness"]["manual_override_basis"],
    ) == (
        200,
        1,
        200,
        "FULLERTON_SGD_MMF",
        "1250.00",
        {"asset_class", "geography", "sector"},
        ov_date.isoformat(),
        f"FULLERTON_SGD_MMF:{ov_date.isoformat()}",
    )
    assert any(link.startswith("price_source:market_data_override:FULLERTON_SGD_MMF:") for link in data["source_links"])


async def test_portfolio_2673_1_create_holding_dividend_posts_balanced_journal_entry(
    client: AsyncClient, db: AsyncSession, test_user, portfolio_with_data
):
    pay_date = date(date.today().year, 3, 15)
    resp = await client.post(
        "/portfolio/AAPL/dividends",
        json={
            "payment_date": pay_date.isoformat(),
            "amount": "85.50",
            "currency": "SGD",
            "dividend_type": "ordinary",
            "notes": "Quarterly cash dividend",
        },
    )
    payload = resp.json()
    list_resp = await client.get("/portfolio/AAPL/dividends")
    matching = next(item for item in list_resp.json() if item["id"] == payload["id"])
    dividend = await db.scalar(select(DividendIncome).where(DividendIncome.id == payload["id"]))
    inv_txn = await db.scalar(
        select(InvestmentTransaction).where(
            InvestmentTransaction.user_id == test_user.id,
            InvestmentTransaction.position_id == dividend.position_id,
            InvestmentTransaction.transaction_type == InvestmentTransactionType.DIVIDEND,
            InvestmentTransaction.transaction_date == pay_date,
        )
    )
    entry = await db.scalar(
        select(JournalEntry)
        .where(JournalEntry.id == inv_txn.journal_entry_id)
        .options(selectinload(JournalEntry.lines))
    )
    income_acct = await db.scalar(
        select(Account).where(
            Account.user_id == test_user.id, Account.type == AccountType.INCOME, Account.code == "4210"
        )
    )
    debits = sum(line.amount for line in entry.lines if line.direction == Direction.DEBIT)
    credits = sum(line.amount for line in entry.lines if line.direction == Direction.CREDIT)
    assert (
        resp.status_code,
        payload["amount"],
        payload["currency"],
        payload["pay_date"],
        payload.get("journal_entry_id") is not None,
        list_resp.status_code,
        matching["journal_entry_id"],
        dividend.amount,
        inv_txn.gross_amount,
        entry.status,
        debits,
        credits,
        any(line.account_id == income_acct.id and line.direction == Direction.CREDIT for line in entry.lines),
    ) == (
        201,
        "85.50",
        "SGD",
        pay_date.isoformat(),
        True,
        200,
        payload["journal_entry_id"],
        Decimal("85.50"),
        Decimal("85.50"),
        JournalEntryStatus.POSTED,
        Decimal("85.50"),
        Decimal("85.50"),
        True,
    )


async def test_portfolio_summary_falls_back_to_ledger_dividend_income_ytd(
    client: AsyncClient, db: AsyncSession, test_user, portfolio_with_data
):
    await create_valid_posted_entry(
        db,
        test_user.id,
        entry_date=date(date.today().year, 2, 10),
        memo="Dividend",
        amount=Decimal("200.00"),
        source_type=JournalEntrySourceType.AUTO_PARSED,
        debit_account_type=AccountType.ASSET,
        credit_account_type=AccountType.INCOME,
    )
    await db.commit()
    resp = await client.get("/portfolio/summary")
    assert (resp.status_code, resp.json()["dividend_income_ytd"]) == (200, "200.00")


@pytest.mark.uc("UC-33")
async def test_record_trade_buy_sell_lifecycle_creates_lots_journal_and_realized_route(
    client: AsyncClient, db: AsyncSession, test_user
) -> None:
    """#2922: POST /portfolio/trades records BUY/SELL lots, balanced entries, and realized lots."""
    buy_resp = await client.post(
        "/portfolio/trades",
        json={
            "side": "BUY",
            "transaction_date": "2026-01-10",
            "asset_identifier": "AAPL",
            "quantity": "10",
            "unit_price": "100.00",
            "currency": "SGD",
            "fees": "5.00",
            "cost_basis_method": "FIFO",
        },
    )
    assert buy_resp.status_code == 201
    buy_data = buy_resp.json()
    assert (
        buy_data["side"],
        buy_data["asset_identifier"],
        Decimal(buy_data["position_quantity"]),
        Decimal(buy_data["cost_basis"]),
    ) == ("BUY", "AAPL", Decimal("10"), Decimal("1005.00"))

    sell_resp = await client.post(
        "/portfolio/trades",
        json={
            "side": "SELL",
            "transaction_date": "2026-02-15",
            "asset_identifier": "AAPL",
            "quantity": "4",
            "unit_price": "150.00",
            "currency": "SGD",
            "fees": "2.00",
            "cost_basis_method": "FIFO",
        },
    )
    assert sell_resp.status_code == 201
    sell_data = sell_resp.json()
    assert (
        sell_data["side"],
        Decimal(sell_data["position_quantity"]),
        Decimal(sell_data["cost_basis"]),
        Decimal(sell_data["realized_pnl"]),
    ) == ("SELL", Decimal("6"), Decimal("402.00"), Decimal("196.00"))

    realized_resp = await client.get("/portfolio/AAPL/realized")
    assert realized_resp.status_code == 200
    lots = realized_resp.json()
    assert len(lots) == 1
    assert (
        Decimal(lots[0]["quantity"]),
        Decimal(lots[0]["basis"]),
        Decimal(lots[0]["proceeds"]),
        Decimal(lots[0]["gain_loss"]),
    ) == (
        Decimal("4"),
        Decimal("402.00"),
        Decimal("598.00"),
        Decimal("196.00"),
    )
