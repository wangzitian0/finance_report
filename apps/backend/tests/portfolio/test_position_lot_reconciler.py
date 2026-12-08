"""Unit tests for V3 dual-table portfolio verifier and non-destructive AVGCOST lot consumption."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import Currency, Money
from src.audit.quantity import Quantity, Unit
from src.audit.unit_price import UnitPrice
from src.ledger import AccountType
from src.ledger.orm.account import Account
from src.portfolio import (
    CostBasisMethod,
    InvestmentAccountingService,
    PortfolioVerificationState,
    TradeAccounts,
    TradeOrder,
    reconcile_position_and_lots,
)
from src.portfolio.orm.portfolio import InvestmentLot


def test_reconcile_position_and_lots_covers_all_four_states() -> None:
    snap_only = reconcile_position_and_lots(
        snapshot_quantity=Decimal("10"),
        snapshot_currency="USD",
        lot_quantity=Decimal("0"),
        lot_cost_basis=None,
        lot_currency=None,
        has_snapshot=True,
    )
    assert snap_only.state is PortfolioVerificationState.SNAPSHOT_ONLY
    assert snap_only.authoritative_cost_basis is None

    lot_only = reconcile_position_and_lots(
        snapshot_quantity=None,
        snapshot_currency=None,
        lot_quantity=Decimal("10"),
        lot_cost_basis=Decimal("1500.00"),
        lot_currency="USD",
        has_snapshot=False,
    )
    assert lot_only.state is PortfolioVerificationState.LOT_ONLY
    assert lot_only.authoritative_cost_basis == Decimal("1500.00")

    verified = reconcile_position_and_lots(
        snapshot_quantity=Decimal("10.000000"),
        snapshot_currency="USD",
        lot_quantity=Decimal("10.000000"),
        lot_cost_basis=Decimal("1500.00"),
        lot_currency="usd",
        has_snapshot=True,
    )
    assert verified.state is PortfolioVerificationState.VERIFIED_DUAL_TABLE
    assert verified.authoritative_cost_basis == Decimal("1500.00")
    assert verified.quantity_delta == Decimal("0.000000")

    drift = reconcile_position_and_lots(
        snapshot_quantity=Decimal("12"),
        snapshot_currency="USD",
        lot_quantity=Decimal("10"),
        lot_cost_basis=Decimal("1500.00"),
        lot_currency="USD",
        has_snapshot=True,
    )
    assert drift.state is PortfolioVerificationState.QUANTITY_DRIFT
    assert drift.quantity_delta == Decimal("2")
    assert drift.authoritative_cost_basis is None

    ccy_drift = reconcile_position_and_lots(
        snapshot_quantity=Decimal("10"),
        snapshot_currency="SGD",
        lot_quantity=Decimal("10"),
        lot_cost_basis=Decimal("1500.00"),
        lot_currency="USD",
        has_snapshot=True,
    )
    assert ccy_drift.state is PortfolioVerificationState.QUANTITY_DRIFT


@pytest.mark.asyncio
async def test_avgcost_sell_preserves_original_lot_unit_cost(db: AsyncSession, test_user) -> None:
    cash = Account(user_id=test_user.id, name="Broker Cash", type=AccountType.ASSET, currency="USD")
    inv = Account(user_id=test_user.id, name="Broker Equity", type=AccountType.ASSET, currency="USD")
    pnl = Account(user_id=test_user.id, name="Realized Gains", type=AccountType.INCOME, currency="USD")
    db.add_all([cash, inv, pnl])
    await db.flush()

    svc = InvestmentAccountingService()
    usd = Currency.of("USD")
    unit = Unit.of("units")
    accounts = TradeAccounts(cash=cash.id, investment=inv.id, realized_pnl=pnl.id)

    await svc.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder(
            transaction_date=date(2026, 1, 5),
            asset_identifier="NVDA",
            quantity=Quantity(Decimal("10"), unit),
            unit_price=UnitPrice(Decimal("100.00"), usd, unit),
            fees=Money(Decimal("0.00"), usd),
            cost_basis_method=CostBasisMethod.AVGCOST.value,
        ),
        accounts=accounts,
    )
    await svc.post_buy(
        db,
        user_id=test_user.id,
        order=TradeOrder(
            transaction_date=date(2026, 1, 10),
            asset_identifier="NVDA",
            quantity=Quantity(Decimal("10"), unit),
            unit_price=UnitPrice(Decimal("200.00"), usd, unit),
            fees=Money(Decimal("0.00"), usd),
            cost_basis_method=CostBasisMethod.AVGCOST.value,
        ),
        accounts=accounts,
    )
    await svc.post_sell(
        db,
        user_id=test_user.id,
        order=TradeOrder(
            transaction_date=date(2026, 1, 20),
            asset_identifier="NVDA",
            quantity=Quantity(Decimal("5"), unit),
            unit_price=UnitPrice(Decimal("250.00"), usd, unit),
            fees=Money(Decimal("0.00"), usd),
            cost_basis_method=CostBasisMethod.AVGCOST.value,
        ),
        accounts=accounts,
    )

    lots = list(
        (
            await db.scalars(
                select(InvestmentLot)
                .where(InvestmentLot.user_id == test_user.id, InvestmentLot.asset_identifier == "NVDA")
                .order_by(InvestmentLot.acquisition_date.asc())
            )
        ).all()
    )
    assert [(lot.acquisition_date, lot.unit_cost, lot.remaining_quantity) for lot in lots] == [
        (date(2026, 1, 5), Decimal("100.000000"), Decimal("5.000000")),
        (date(2026, 1, 10), Decimal("200.000000"), Decimal("10.000000")),
    ]
