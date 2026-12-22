"""An imported position has no cost basis until a purchase is recorded (#2920)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.orm.layer2 import AtomicPosition
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.portfolio import (
    InvestmentAccountingService,
    PortfolioService,
    PositionService,
    TradeAccounts,
    TradeOrder,
    build_investment_performance_report_schedule,
)
from src.portfolio.orm.portfolio import InvestmentTransaction, InvestmentTransactionType, ManagedPosition
from src.portfolio.extension.portfolio_market import (
    portfolio_market_adjustment_lines_from_basis as _portfolio_market_adjustment_lines_from_basis,
    portfolio_market_basis_by_account as _portfolio_market_basis_by_account,
)

JUNE = date(2026, 6, 30)
SEPTEMBER = date(2026, 9, 30)


def _snapshot(user_id: object, snapshot_date: date, market_value: str) -> AtomicPosition:
    return AtomicPosition(
        user_id=user_id,
        snapshot_date=snapshot_date,
        asset_identifier="VWRA",
        broker="Moomoo",
        quantity=Decimal("10"),
        market_value=Decimal(market_value),
        currency="SGD",
        dedup_hash=f"vwra_2920_{snapshot_date.isoformat()}",
        source_documents={},
    )


async def _import_two_snapshots(db: AsyncSession, user_id: object) -> ManagedPosition:
    for snapshot in (_snapshot(user_id, JUNE, "2000.00"), _snapshot(user_id, SEPTEMBER, "2100.00")):
        db.add(snapshot)
        await db.flush()
        await PositionService().reconcile_positions(db, user_id)
    return (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == user_id))).scalar_one()


async def test_reconcile_stores_no_cost_basis_for_a_position_without_a_purchase(db, test_user):
    position = await _import_two_snapshots(db, test_user.id)

    assert (position.quantity, position.cost_basis, position.position_metadata["latest_snapshot_date"]) == (
        Decimal("10"),
        None,
        SEPTEMBER.isoformat(),
    )


async def test_reconcile_counts_a_position_as_updated_only_when_the_snapshot_date_changes(db, test_user):
    service = PositionService()
    db.add(_snapshot(test_user.id, JUNE, "2000.00"))
    await db.flush()
    created = await service.reconcile_positions(db, test_user.id)
    unchanged = await service.reconcile_positions(db, test_user.id)
    db.add(_snapshot(test_user.id, SEPTEMBER, "2100.00"))
    await db.flush()
    later = await service.reconcile_positions(db, test_user.id)

    assert [(r.created, r.updated) for r in (created, unchanged, later)] == [(1, 0), (0, 0), (0, 1)]


async def test_holdings_return_no_cost_and_no_profit_without_a_purchase(db, test_user):
    await _import_two_snapshots(db, test_user.id)
    service = PortfolioService()

    current = (await service.get_holdings(db, test_user.id, base_currency="SGD"))[0]
    as_of_june = (await service.get_holdings(db, test_user.id, as_of_date=JUNE, base_currency="SGD"))[0]
    summary = await service.get_portfolio_summary(db, test_user.id, base_currency="SGD")

    assert [
        (h.market_value, h.cost_basis, h.native_cost_basis, h.unrealized_pnl, h.unrealized_pnl_percent)
        for h in (current, as_of_june)
    ] == [
        (Decimal("2100.00"), None, None, None, None),
        (Decimal("2000.00"), None, None, None, None),
    ]
    assert (
        summary.total_market_value,
        summary.total_cost_basis,
        summary.total_unrealized_pnl,
        summary.total_unrealized_pnl_percent,
        summary.net_pnl,
        summary.positions_without_cost_count,
    ) == (Decimal("2100.00"), None, None, None, None, 1)


async def test_one_position_without_a_purchase_empties_the_summary_totals_of_two_positions(db, test_user):
    cash = Account(user_id=test_user.id, name="Brokerage Cash", type=AccountType.ASSET, currency="SGD")
    broker = Account(user_id=test_user.id, name="Moomoo", type=AccountType.ASSET, currency="SGD")
    db.add_all([cash, broker])
    await db.flush()
    await InvestmentAccountingService().post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=date(2026, 6, 15),
            asset_identifier="ES3",
            quantity=Decimal("10"),
            unit_price=Decimal("180.00"),
            currency="SGD",
        ),
        accounts=TradeAccounts(cash=cash.id, investment=broker.id),
    )
    bought = _snapshot(test_user.id, SEPTEMBER, "2000.00")
    bought.asset_identifier, bought.dedup_hash = "ES3", "es3_2920_summary"
    db.add_all([bought, _snapshot(test_user.id, SEPTEMBER, "2100.00")])
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)
    service = PortfolioService()

    by_asset = {h.asset_identifier: h for h in await service.get_holdings(db, test_user.id, base_currency="SGD")}
    summary = await service.get_portfolio_summary(db, test_user.id, base_currency="SGD")

    assert {asset: (h.cost_basis, h.unrealized_pnl) for asset, h in by_asset.items()} == {
        "ES3": (Decimal("1800.00"), Decimal("200.00")),
        "VWRA": (None, None),
    }
    assert (
        summary.total_market_value,
        summary.total_cost_basis,
        summary.total_unrealized_pnl,
        summary.net_pnl,
        summary.positions_without_cost_count,
    ) == (Decimal("4100.00"), None, None, None, 1)


async def test_performance_schedule_row_has_no_cost_and_no_profit_without_a_purchase(db, test_user):
    await _import_two_snapshots(db, test_user.id)

    schedule = await build_investment_performance_report_schedule(
        db, test_user.id, period_start=date(2026, 7, 1), period_end=SEPTEMBER, as_of_date=SEPTEMBER, currency="SGD"
    )
    row = schedule.holdings[0]

    assert (row.market_value, row.cost_basis, row.unrealized_pnl, schedule.unrealized_pnl) == (
        Decimal("2100.00"),
        None,
        None,
        None,
    )
    assert "No purchase is recorded for VWRA; cost basis and unrealized profit are not available." in schedule.notes


async def test_balance_sheet_basis_carries_zero_ledger_cost_without_a_purchase(db, test_user):
    position = await _import_two_snapshots(db, test_user.id)

    basis = await _portfolio_market_basis_by_account(db, test_user.id, as_of_date=SEPTEMBER, target_currency="SGD")

    assert (basis[position.account_id]["market_value"], basis[position.account_id]["cost_basis"]) == (
        Decimal("2100.00"),
        Decimal("0"),
    )


@pytest.mark.uc("UC-35")
async def test_recorded_purchase_gives_the_cost_and_a_later_snapshot_keeps_it(db, test_user):
    cash = Account(user_id=test_user.id, name="Brokerage Cash", type=AccountType.ASSET, currency="SGD")
    broker = Account(user_id=test_user.id, name="Moomoo", type=AccountType.ASSET, currency="SGD")
    db.add_all([cash, broker, _snapshot(test_user.id, date(2026, 5, 31), "0.00")])
    await db.flush()
    await InvestmentAccountingService().post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=date(2026, 6, 15),
            asset_identifier="VWRA",
            quantity=Decimal("10"),
            unit_price=Decimal("180.00"),
            currency="SGD",
            fees=Decimal("5.00"),
        ),
        accounts=TradeAccounts(cash=cash.id, investment=broker.id),
    )
    position = await _import_two_snapshots(db, test_user.id)
    service = PortfolioService()

    by_date = {
        as_of: (await service.get_holdings(db, test_user.id, as_of_date=as_of, base_currency="SGD"))[0]
        for as_of in (date(2026, 5, 31), JUNE, SEPTEMBER)
    }
    current = (await service.get_holdings(db, test_user.id, base_currency="SGD"))[0]

    assert position.cost_basis == Decimal("1805.00")
    assert {as_of: (h.cost_basis, h.unrealized_pnl) for as_of, h in by_date.items()} == {
        date(2026, 5, 31): (None, None),
        JUNE: (Decimal("1805.00"), Decimal("195.00")),
        SEPTEMBER: (Decimal("1805.00"), Decimal("295.00")),
    }
    assert (current.cost_basis, current.unrealized_pnl, current.unrealized_pnl_percent) == (
        Decimal("1805.00"),
        Decimal("295.00"),
        Decimal("16.34"),
    )


@pytest.mark.parametrize("method", ["FIFO", "LIFO", "AvgCost"])
async def test_cost_of_today_equals_cost_from_the_trade_rows_after_a_buy_and_a_sale(db, test_user, method):
    cash = Account(user_id=test_user.id, name="Brokerage Cash", type=AccountType.ASSET, currency="SGD")
    broker = Account(user_id=test_user.id, name="Moomoo", type=AccountType.ASSET, currency="SGD")
    pnl = Account(user_id=test_user.id, name="Realized P&L", type=AccountType.INCOME, currency="SGD")
    db.add_all([cash, broker, pnl])
    await db.flush()
    service, accounts = (
        InvestmentAccountingService(),
        TradeAccounts(cash=cash.id, investment=broker.id, realized_pnl=pnl.id),
    )
    for day, quantity, price in ((1, "6", "100.00"), (2, "4", "150.00")):
        await service.post_buy(
            db,
            user_id=test_user.id,
            order=TradeOrder.create(
                transaction_date=date(2026, 6, day),
                asset_identifier="VWRA",
                quantity=Decimal(quantity),
                unit_price=Decimal(price),
                currency="SGD",
                cost_basis_method=method,
            ),
            accounts=accounts,
        )
    sold = await service.post_sell(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=date(2026, 6, 20),
            asset_identifier="VWRA",
            quantity=Decimal("5"),
            unit_price=Decimal("200.00"),
            currency="SGD",
            cost_basis_method=method,
        ),
        accounts=accounts,
    )
    db.add(_snapshot(test_user.id, JUNE, "1000.00"))
    await db.flush()
    portfolio = PortfolioService()

    current = (await portfolio.get_holdings(db, test_user.id, base_currency="SGD"))[0]
    as_of_june = (await portfolio.get_holdings(db, test_user.id, as_of_date=JUNE, base_currency="SGD"))[0]

    expected = {"FIFO": Decimal("700.00"), "LIFO": Decimal("500.00"), "AvgCost": Decimal("600.00")}[method]
    assert (sold.position.cost_basis, current.cost_basis, as_of_june.cost_basis) == (expected, expected, expected)


async def test_a_sale_without_a_recorded_purchase_gives_no_cost_at_a_past_date(db, test_user):
    position = await _import_two_snapshots(db, test_user.id)
    db.add(
        InvestmentTransaction(
            user_id=test_user.id,
            position_id=position.id,
            transaction_date=date(2026, 7, 15),
            transaction_type=InvestmentTransactionType.SELL,
            asset_identifier="VWRA",
            quantity=Decimal("1"),
            unit_price=Decimal("210.00"),
            gross_amount=Decimal("210.00"),
            fees=Decimal("0.00"),
            currency="SGD",
            cost_basis=Decimal("50.00"),
            realized_pnl=Decimal("160.00"),
        )
    )
    await db.flush()

    holding = (await PortfolioService().get_holdings(db, test_user.id, as_of_date=SEPTEMBER, base_currency="SGD"))[0]

    assert (holding.cost_basis, holding.unrealized_pnl) == (None, None)


async def test_a_disposed_imported_position_does_not_empty_the_schedule_total(db, test_user):
    cash = Account(user_id=test_user.id, name="Brokerage Cash", type=AccountType.ASSET, currency="SGD")
    broker = Account(user_id=test_user.id, name="Moomoo", type=AccountType.ASSET, currency="SGD")
    db.add_all([cash, broker])
    await db.flush()
    await InvestmentAccountingService().post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=date(2026, 6, 15),
            asset_identifier="VWRA",
            quantity=Decimal("10"),
            unit_price=Decimal("180.00"),
            currency="SGD",
        ),
        accounts=TradeAccounts(cash=cash.id, investment=broker.id),
    )
    await _import_two_snapshots(db, test_user.id)
    for snapshot_date, quantity in ((JUNE, "3"), (SEPTEMBER, "0")):
        sold_out = _snapshot(test_user.id, snapshot_date, "300.00" if quantity != "0" else "0.00")
        sold_out.asset_identifier, sold_out.quantity = "ES3", Decimal(quantity)
        sold_out.dedup_hash = f"es3_2920_{snapshot_date.isoformat()}"
        db.add(sold_out)
        await db.flush()
        await PositionService().reconcile_positions(db, test_user.id)

    schedule = await build_investment_performance_report_schedule(
        db, test_user.id, period_start=date(2026, 7, 1), period_end=SEPTEMBER, as_of_date=SEPTEMBER, currency="SGD"
    )

    assert (
        {row.asset_identifier: (row.cost_basis, row.unrealized_pnl) for row in schedule.holdings},
        schedule.unrealized_pnl,
        [note for note in schedule.notes if note.startswith("No purchase is recorded")],
    ) == ({"VWRA": (Decimal("1800.00"), Decimal("300.00")), "ES3": (None, None)}, Decimal("300.00"), [])


async def test_balance_sheet_adds_the_full_market_value_when_the_broker_account_holds_ledger_cash(db, test_user):
    position = await _import_two_snapshots(db, test_user.id)
    basis = await _portfolio_market_basis_by_account(db, test_user.id, as_of_date=SEPTEMBER, target_currency="SGD")

    lines = _portfolio_market_adjustment_lines_from_basis(
        basis,
        asset_lines=[{"account_id": position.account_id, "amount": Decimal("5000.00")}],
        target_currency="SGD",
    )

    assert [line["amount"] for line in lines] == [Decimal("2100.00")]


async def test_partial_purchase_coverage_returns_no_cost_until_covered(db: AsyncSession, test_user) -> None:
    """#2922: Partial BUY quantity must not label snapshot quantity with partial cost basis."""
    accounting = InvestmentAccountingService()
    cash = Account(user_id=test_user.id, name="Broker Cash", type=AccountType.ASSET, currency="SGD")
    inv = Account(user_id=test_user.id, name="Moomoo", type=AccountType.ASSET, currency="SGD")
    db.add_all([cash, inv])
    await db.flush()

    await accounting.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=JUNE,
            asset_identifier="SPY",
            quantity=Decimal("40"),
            unit_price=Decimal("100.00"),
            currency="SGD",
        ),
        accounts=TradeAccounts(cash=cash.id, investment=inv.id),
    )
    snap = AtomicPosition(
        user_id=test_user.id,
        snapshot_date=SEPTEMBER,
        asset_identifier="SPY",
        broker="Moomoo",
        quantity=Decimal("100"),
        market_value=Decimal("12000.00"),
        currency="SGD",
        dedup_hash="spy_partial_2922",
        source_documents={},
    )
    db.add(snap)
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)

    holdings = await PortfolioService().get_holdings(db, test_user.id, base_currency="SGD")
    spy = next(h for h in holdings if h.asset_identifier == "SPY")
    assert (spy.quantity, spy.cost_basis, spy.unrealized_pnl) == (Decimal("100"), None, None)

    await accounting.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=JUNE,
            asset_identifier="SPY",
            quantity=Decimal("60"),
            unit_price=Decimal("100.00"),
            currency="SGD",
        ),
        accounts=TradeAccounts(cash=cash.id, investment=inv.id),
    )
    position = (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == test_user.id))).scalar_one()
    position.quantity = Decimal("100")
    await db.flush()

    covered = await PortfolioService().get_holdings(db, test_user.id, base_currency="SGD")
    spy_covered = next(h for h in covered if h.asset_identifier == "SPY")
    assert (spy_covered.quantity, spy_covered.cost_basis, spy_covered.unrealized_pnl) == (
        Decimal("100"),
        Decimal("10000.00"),
        Decimal("2000.00"),
    )


async def test_snapshot_currency_change_converts_purchase_cost_without_relabeling(db: AsyncSession, test_user) -> None:
    """#2922: Snapshot currency switch must convert original purchase FX rather than relabeling."""
    from src.pricing.orm.market_data import FxRate

    cash = Account(user_id=test_user.id, name="USD Cash", type=AccountType.ASSET, currency="USD")
    inv = Account(user_id=test_user.id, name="BrokerX", type=AccountType.ASSET, currency="USD")
    db.add_all([cash, inv])
    await db.flush()

    await InvestmentAccountingService().post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=JUNE,
            asset_identifier="QQQ",
            quantity=Decimal("10"),
            unit_price=Decimal("100.00"),
            currency="USD",
        ),
        accounts=TradeAccounts(cash=cash.id, investment=inv.id),
    )
    snap = AtomicPosition(
        user_id=test_user.id,
        snapshot_date=SEPTEMBER,
        asset_identifier="QQQ",
        broker="BrokerX",
        quantity=Decimal("10"),
        market_value=Decimal("1500.00"),
        currency="SGD",
        dedup_hash="qqq_fx_relabel_2922",
        source_documents={},
    )
    db.add_all(
        [
            snap,
            FxRate(base_currency="USD", quote_currency="SGD", rate=Decimal("1.350000"), rate_date=JUNE, source="test"),
            FxRate(
                base_currency="USD", quote_currency="SGD", rate=Decimal("1.350000"), rate_date=SEPTEMBER, source="test"
            ),
        ]
    )
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)

    holdings = await PortfolioService().get_holdings(db, test_user.id, base_currency="SGD")
    qqq = next(h for h in holdings if h.asset_identifier == "QQQ")
    assert (qqq.cost_basis, qqq.native_cost_basis, qqq.native_currency, qqq.unrealized_pnl) == (
        Decimal("1350.00"),
        Decimal("1000.00"),
        "USD",
        Decimal("150.00"),
    )


async def test_imported_snapshot_with_stated_cost_basis_powers_holdings_without_ledger_leak(db, test_user):
    """#2920/#2962: Stated AtomicPosition cost_basis surfaces in holdings while ledger balance-sheet basis stays 0."""
    snap = AtomicPosition(
        user_id=test_user.id,
        snapshot_date=SEPTEMBER,
        asset_identifier="FXAIX",
        broker="Fidelity",
        quantity=Decimal("10"),
        market_value=Decimal("2100.00"),
        cost_basis=Decimal("1800.00"),
        unit_cost=Decimal("180.000000"),
        currency="SGD",
        dedup_hash="fxaix_2920_stated_cost",
        source_documents={},
    )
    db.add(snap)
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)

    service = PortfolioService()
    current = (await service.get_holdings(db, test_user.id, base_currency="SGD"))[0]
    as_of_sep = (await service.get_holdings(db, test_user.id, as_of_date=SEPTEMBER, base_currency="SGD"))[0]
    summary = await service.get_portfolio_summary(db, test_user.id, base_currency="SGD")
    position = (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == test_user.id))).scalar_one()
    basis = await _portfolio_market_basis_by_account(db, test_user.id, as_of_date=SEPTEMBER, target_currency="SGD")

    assert position.cost_basis is None
    assert basis[position.account_id]["cost_basis"] == Decimal("0")
    assert (current.cost_basis, current.unrealized_pnl, as_of_sep.cost_basis, as_of_sep.unrealized_pnl) == (
        Decimal("1800.00"),
        Decimal("300.00"),
        Decimal("1800.00"),
        Decimal("300.00"),
    )
    assert (summary.total_cost_basis, summary.total_unrealized_pnl, summary.positions_without_cost_count) == (
        Decimal("1800.00"),
        Decimal("300.00"),
        0,
    )


async def test_trade_only_holding_falls_back_to_latest_trade_price_and_summary_realized_pnl(db, test_user):
    """#2962: Trade-only positions without MarketDataPoint use latest trade price and include realized PnL in summary."""
    cash = Account(user_id=test_user.id, name="Brokerage Cash", type=AccountType.ASSET, currency="SGD")
    broker = Account(user_id=test_user.id, name="Fidelity", type=AccountType.ASSET, currency="SGD")
    pnl = Account(user_id=test_user.id, name="Realized P&L", type=AccountType.INCOME, currency="SGD")
    db.add_all([cash, broker, pnl])
    await db.flush()

    acct_svc = InvestmentAccountingService()
    accounts = TradeAccounts(cash=cash.id, investment=broker.id, realized_pnl=pnl.id)
    await acct_svc.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=JUNE,
            asset_identifier="NVDA",
            quantity=Decimal("10"),
            unit_price=Decimal("100.00"),
            currency="SGD",
        ),
        accounts=accounts,
    )
    await acct_svc.post_sell(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=SEPTEMBER,
            asset_identifier="NVDA",
            quantity=Decimal("4"),
            unit_price=Decimal("150.00"),
            currency="SGD",
        ),
        accounts=accounts,
    )
    await db.flush()

    portfolio = PortfolioService()
    holdings = await portfolio.get_holdings(db, test_user.id, base_currency="SGD")
    summary = await portfolio.get_portfolio_summary(db, test_user.id, base_currency="SGD")
    assert len(holdings) == 1
    assert (holdings[0].quantity, holdings[0].market_value, holdings[0].cost_basis, holdings[0].unrealized_pnl) == (
        Decimal("6.000000"),
        Decimal("900.00"),
        Decimal("600.00"),
        Decimal("300.00"),
    )
    assert (summary.total_unrealized_pnl, summary.total_realized_pnl, summary.net_pnl) == (
        Decimal("300.00"),
        Decimal("200.00"),
        Decimal("500.00"),
    )


async def test_3tier_point_in_time_holdings_trades_snapshots_performance_and_allocation(
    db: AsyncSession, test_user
) -> None:
    """#2962: 3-tier point-in-time reconstruction keeps historical holdings, performance, allocation, and BS accurate."""
    from datetime import timedelta

    from src.portfolio.extension.allocation import get_sector_allocation
    from src.portfolio.extension.holdings import list_point_in_time_valued_positions
    from src.portfolio.extension.performance import _get_portfolio_value

    june1 = date(2026, 6, 1)
    june15 = date(2026, 6, 15)
    july1 = date(2026, 7, 1)
    aug1 = date(2026, 8, 1)

    cash = Account(user_id=test_user.id, name="Broker Cash", type=AccountType.ASSET, code="AUTO-BANK", currency="SGD")
    inv = Account(user_id=test_user.id, name="IBKR", type=AccountType.ASSET, code="AUTO-ASSET", currency="SGD")
    pnl = Account(user_id=test_user.id, name="Realized P&L", type=AccountType.INCOME, currency="SGD")
    db.add_all([cash, inv, pnl])
    await db.flush()

    acct_svc = InvestmentAccountingService()
    accts = TradeAccounts(cash=cash.id, investment=inv.id, realized_pnl=pnl.id)
    # June 1: BUY 10 NVDA @ 100 (trade-only, no AtomicPosition)
    await acct_svc.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=june1,
            asset_identifier="NVDA",
            quantity=Decimal("10"),
            unit_price=Decimal("100.00"),
            currency="SGD",
        ),
        accounts=accts,
    )
    # June 15: Snapshot for AAPL (qty=5, mv=1000)
    db.add(
        AtomicPosition(
            user_id=test_user.id,
            snapshot_date=june15,
            asset_identifier="AAPL",
            broker="IBKR",
            quantity=Decimal("5"),
            market_value=Decimal("1000.00"),
            currency="SGD",
            sector="Technology",
            dedup_hash="aapl_pit_june15",
            source_documents={},
        )
    )
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)

    # July 1: Full SELL of NVDA + BUY 3 AAPL (post-snapshot BUY)
    await acct_svc.post_sell(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=july1,
            asset_identifier="NVDA",
            quantity=Decimal("10"),
            unit_price=Decimal("120.00"),
            currency="SGD",
        ),
        accounts=accts,
    )
    await acct_svc.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=july1,
            asset_identifier="AAPL",
            quantity=Decimal("3"),
            unit_price=Decimal("220.00"),
            currency="SGD",
        ),
        accounts=accts,
    )
    # Aug 1: Re-buy 4 NVDA @ 130 (clears disposal_date on ManagedPosition, must not corrupt June 15!)
    await acct_svc.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder.create(
            transaction_date=aug1,
            asset_identifier="NVDA",
            quantity=Decimal("4"),
            unit_price=Decimal("130.00"),
            currency="SGD",
        ),
        accounts=accts,
    )
    await db.flush()

    svc = PortfolioService()
    h_june15 = {
        h.asset_identifier: h for h in await svc.get_holdings(db, test_user.id, as_of_date=june15, base_currency="SGD")
    }
    h_july1 = {
        h.asset_identifier: h for h in await svc.get_holdings(db, test_user.id, as_of_date=july1, base_currency="SGD")
    }
    h_aug1 = {
        h.asset_identifier: h for h in await svc.get_holdings(db, test_user.id, as_of_date=aug1, base_currency="SGD")
    }

    # June 15: NVDA trade-only (qty 10) + AAPL snapshot (qty 5)
    assert (h_june15["NVDA"].quantity, h_june15["NVDA"].market_value, h_june15["AAPL"].quantity) == (
        Decimal("10.000000"),
        Decimal("1000.00"),
        Decimal("5.000000"),
    )
    # July 1: NVDA disposed, AAPL = snapshot(5) + post-snapshot BUY(3) = 8
    assert ("NVDA" not in h_july1) and h_july1["AAPL"].quantity == Decimal("8.000000")
    # Aug 1: NVDA re-bought (qty 4)
    assert h_aug1["NVDA"].quantity == Decimal("4.000000")

    # Performance & allocation include trade-only NVDA on June 15
    total_val_june15 = await _get_portfolio_value(db, test_user.id, june15, base_currency="SGD")
    sector_alloc = await get_sector_allocation(db, test_user.id, as_of_date=june15, base_currency="SGD")
    assert total_val_june15 == Decimal("2000.00")
    assert {item.category: item.value for item in sector_alloc} == {
        "Technology": Decimal("1000.00"),
        "Unknown": Decimal("1000.00"),
    }
    valued = await list_point_in_time_valued_positions(db, test_user.id, as_of_date=june15, base_currency="SGD")
    assert len(valued) == 2

    # Balance sheet basis on June 15 uses point-in-time quantities, not August re-buy quantities
    basis_june15 = await _portfolio_market_basis_by_account(db, test_user.id, as_of_date=june15, target_currency="SGD")
    assert basis_june15[inv.id]["market_value"] == Decimal("2000.00")
    assert timedelta(days=1).days == 1


@pytest.mark.uc("UC-35")
async def test_manual_price_override_precedence_over_synced_price_and_snapshot(db: AsyncSession, test_user) -> None:
    """Manual price overrides take priority #1 over synced stock prices and atomic snapshots."""
    from src.portfolio.extension.holdings import list_point_in_time_valued_positions
    from src.pricing.base.observation import PriceSource
    from src.pricing.orm.market_data import StockPrice
    from src.pricing.orm.market_data_override import MarketDataOverride

    as_of = date(2025, 4, 30)
    db.add(Account(user_id=test_user.id, name="IBKR", type=AccountType.ASSET, code="AUTO-ASSET", currency="USD"))
    db.add(
        AtomicPosition(
            user_id=test_user.id,
            snapshot_date=as_of,
            asset_identifier="AAPL",
            broker="IBKR",
            quantity=Decimal("10"),
            market_value=Decimal("2000.00"),
            currency="USD",
            dedup_hash="aapl_override_precedence_20250430",
            source_documents={},
        )
    )
    db.add(
        StockPrice(
            symbol="AAPL",
            price=Decimal("212.50"),
            currency="USD",
            price_date=as_of,
            source="yahoo",
        )
    )
    db.add(
        MarketDataOverride(
            user_id=test_user.id,
            asset_identifier="AAPL",
            price_date=as_of,
            price=Decimal("225.00"),
            currency="USD",
            source=PriceSource.MANUAL,
        )
    )
    await db.flush()
    await PositionService().reconcile_positions(db, test_user.id)

    holdings = await PortfolioService().get_holdings(db, test_user.id, as_of_date=as_of, base_currency="USD")
    valued = await list_point_in_time_valued_positions(db, test_user.id, as_of_date=as_of, base_currency="USD")

    assert len(holdings) == 1
    assert holdings[0].asset_identifier == "AAPL"
    assert holdings[0].market_value == Decimal("2250.00")
    assert len(valued) == 1
    assert valued[0].base_market_value == Decimal("2250.00")
