"""Portfolio market-value adjustment calculation (portfolio-owned)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.audit.money import Currency, Money, to_money
from src.audit.quantity import Quantity, Unit
from src.audit.unit_price import UnitPrice
from src.ledger import (
    NON_CASH_ASSET_CODES,
    AccountLike,
    AccountType,
    account_balances_up_to,
    list_accounts_by_ids,
)
from src.observability import get_logger
from src.portfolio.base.errors import AssetNotFoundError
from src.portfolio.extension.holdings import PointInTimePositionFact, PortfolioService, resolve_point_in_time_positions
from src.portfolio.orm.portfolio import ManagedPosition
from src.pricing import FxWarning, ManualValuationLiquidityClass, PricingError, convert_money

logger = get_logger(__name__)

_PORTFOLIO_QUANTITY_UNIT = "units"


def _single_source_currency(source_currencies: set[str], fallback: str) -> str:
    if len(source_currencies) == 1:
        return next(iter(source_currencies))
    return fallback.upper()


async def portfolio_eval_date(db: AsyncSession, user_id: UUID, as_of_date: date) -> date:
    """Return the date on which the portfolio is valued for ``as_of_date``."""
    if as_of_date == date.today():
        return await PortfolioService()._default_holdings_eval_date(db, user_id)
    return as_of_date


def held_on(position: ManagedPosition, eval_date: date) -> bool:
    """Return True when ``position`` is held on ``eval_date``."""
    return position.acquisition_date <= eval_date and (
        position.disposal_date is None or position.disposal_date > eval_date
    )


async def load_portfolio_positions(db: AsyncSession, user_id: UUID) -> list[tuple[ManagedPosition, AccountLike]]:
    """Return every position of the user with its broker account."""
    positions = list(
        (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == user_id))).scalars().all()
    )
    if not positions:
        return []
    accounts = await list_accounts_by_ids(
        db, user_id=user_id, account_ids={position.account_id for position in positions}
    )
    return [(position, accounts[position.account_id]) for position in positions if position.account_id in accounts]


async def portfolio_market_basis_by_account(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    target_currency: str,
    warnings: list[FxWarning] | None = None,
) -> dict[UUID, dict[str, Any]]:
    """Return converted portfolio market/cost-basis totals by broker account."""
    eval_date = await portfolio_eval_date(db, user_id, as_of_date)
    positions = list(
        (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == user_id))).scalars().all()
    )
    if not positions:
        return {}
    accounts = await list_accounts_by_ids(
        db, user_id=user_id, account_ids={position.account_id for position in positions}
    )
    return await portfolio_basis_for_positions(
        db,
        user_id,
        [(position, accounts[position.account_id]) for position in positions if position.account_id in accounts],
        eval_date=eval_date,
        target_currency=target_currency,
        warnings=warnings,
    )


async def portfolio_basis_for_positions(
    db: AsyncSession,
    user_id: UUID,
    positions: Sequence[tuple[ManagedPosition, AccountLike]],
    *,
    eval_date: date,
    target_currency: str,
    warnings: list[FxWarning] | None = None,
) -> dict[UUID, dict[str, Any]]:
    """Value the held ``positions`` on ``eval_date`` and total them by broker account.

    A securities account has nothing but holdings booked on it, and its value takes the place of that balance. An
    account with a list of a file states what is held on the date of the list: it is worth the list, plus what
    was traded since, which the books hold at cost.
    """
    if not positions:
        return {}
    portfolio_service = PortfolioService()
    resolved_facts: list[PointInTimePositionFact] = await resolve_point_in_time_positions(
        db,
        user_id,
        as_of_date=eval_date,
        include_disposed=True,
        managed_positions=[position for position, _ in positions],
        account_names={position.account_id: account.name for position, account in positions},
    )
    account_by_id = {account.id: account for _, account in positions}
    basis_by_account: dict[UUID, dict[str, Any]] = {}
    securities = {
        account_id
        for account_id, account in account_by_id.items()
        if (account.code or "").strip().upper() in NON_CASH_ASSET_CODES
    }
    listed_on: dict[UUID, date] = {}
    for item in resolved_facts:
        if item.snapshot is not None and item.position.account_id in securities:
            day = item.snapshot.snapshot_date
            listed_on[item.position.account_id] = max(day, listed_on.get(item.position.account_id, day))
    unvalued: set[UUID] = set()

    def total_of(account: AccountLike) -> dict[str, Any]:
        return basis_by_account.setdefault(
            account.id,
            {
                "account_name": account.name,
                "account_parent_id": account.parent_id,
                "market_value": Decimal("0"),
                "cost_basis": Decimal("0"),
                "source_currencies": set(),
                # (identifier, asset type or None, market value, cost basis) of each holding, to present by type.
                "holdings": [],
            },
        )

    for item in resolved_facts:
        position = item.position
        account = account_by_id.get(position.account_id)
        quantity = item.quantity
        if position.account_id in listed_on:
            # A trade after the list is on the account at cost. Only the listed quantity is valued.
            if item.snapshot is None:
                continue
            quantity = Quantity(item.snapshot.quantity, Unit.of(_PORTFOLIO_QUANTITY_UNIT)).quantize()
        if account is None or quantity.is_zero():
            continue
        source_currency = position.currency.upper()
        try:
            latest_price = await portfolio_service._get_latest_price(db, position, eval_date, user_id)
        except AssetNotFoundError:
            unvalued.add(account.id)
            logger.debug(
                "Skipping portfolio valuation without market price",
                position_id=str(position.id),
                asset_identifier=position.asset_identifier,
                as_of_date=eval_date.isoformat(),
            )
            if warnings is not None:
                warnings.append(
                    {
                        "type": "missing_portfolio_price_as_of_date",
                        "asset_identifier": position.asset_identifier,
                        "account_id": str(position.account_id),
                        "as_of_date": eval_date.isoformat(),
                        "message": (
                            f"No price data available for {position.asset_identifier} on or "
                            f"before {eval_date.isoformat()}; excluded from this total."
                        ),
                    }
                )
            continue
        except PricingError as exc:
            if warnings is None:
                raise
            unvalued.add(account.id)
            warnings.append(
                {
                    "type": "missing_fx_portfolio_rate",
                    "asset_identifier": position.asset_identifier,
                    "account_id": str(position.account_id),
                    "as_of_date": eval_date.isoformat(),
                    "rate_date": eval_date.isoformat(),
                    "message": str(exc),
                }
            )
            continue

        position_quantity = quantity
        market_value = (
            UnitPrice(
                latest_price,
                Currency.of(source_currency),
                Unit.of(_PORTFOLIO_QUANTITY_UNIT),
            )
            * position_quantity
        )
        # Only ledger-recorded trades or ManagedPosition.cost_basis carry ledger cost basis (#2920; never AtomicPosition.cost_basis).
        recorded = item.recorded_summary
        if recorded is not None and recorded.distinct_currencies == 1 and recorded.currency:
            cost_basis = Money(max(recorded.net_cost, Decimal("0.00")), Currency.of(recorded.currency))
        else:
            cost_basis = position.cost_basis_money or Money.zero(Currency.of(source_currency))
        if source_currency != target_currency.upper():
            try:
                market_value = await convert_money(
                    db, market_value, target_currency, rate_date=eval_date, lazy_load=False, derive_stored=True
                )
                cost_basis = await convert_money(
                    db, cost_basis, target_currency, rate_date=eval_date, lazy_load=False, derive_stored=True
                )
            except PricingError as exc:
                if warnings is None:
                    raise
                unvalued.add(account.id)
                warnings.append(
                    {
                        "type": "missing_fx_portfolio_rate",
                        "base_currency": source_currency,
                        "quote_currency": target_currency.upper(),
                        "asset_identifier": position.asset_identifier,
                        "account_id": str(position.account_id),
                        "as_of_date": eval_date.isoformat(),
                        "rate_date": eval_date.isoformat(),
                        "message": str(exc),
                    }
                )
                continue

        basis = total_of(account)
        asset_type = item.snapshot.asset_type if item.snapshot else None
        basis["holdings"].append((position.asset_identifier, asset_type, market_value.amount, cost_basis.amount))
        basis["market_value"] = Decimal(str(basis["market_value"])) + market_value.amount
        basis["cost_basis"] = Decimal(str(basis["cost_basis"])) + cost_basis.amount
        basis["source_currencies"].add(source_currency)

    for account_id in listed_on:
        # A list that holds nothing more is worth 0, and still takes the place of the balance.
        total_of(account_by_id[account_id])
    booked = await account_balances_up_to(db, user_id, listed_on)
    for account_id in (securities & basis_by_account.keys()) - unvalued:
        if account_id not in listed_on:
            basis_by_account[account_id]["securities_only"] = True
            continue
        total = Decimal("0")
        for currency, amount in booked.get(account_id, {}).items():
            money = Money(amount, Currency.of(currency))
            if currency != target_currency.upper():
                money = await convert_money(
                    db, money, target_currency, rate_date=eval_date, lazy_load=False, derive_stored=True
                )
            total += money.amount
        basis_by_account[account_id]["booked_on_list_date"] = total

    return basis_by_account


async def build_portfolio_market_adjustment_lines(
    db: AsyncSession,
    user_id: UUID,
    *,
    as_of_date: date,
    target_currency: str,
    asset_lines: Sequence[dict[str, Any]],
    warnings: list[FxWarning] | None = None,
) -> list[dict[str, Any]]:
    """Build market-value adjustment lines for active portfolio positions."""
    basis_by_account = await portfolio_market_basis_by_account(
        db,
        user_id,
        as_of_date=as_of_date,
        target_currency=target_currency,
        warnings=warnings,
    )
    return portfolio_market_adjustment_lines_from_basis(
        basis_by_account, asset_lines=asset_lines, target_currency=target_currency
    )


def split_cost_basis_and_residual(
    amount: Decimal,
    line: dict[str, Any],
    basis: dict[str, Any] | None,
) -> tuple[Decimal, Decimal] | None:
    """Split a ledger brokerage line into (securities cost_basis, residual cash) when applicable."""
    source_type = str(line.get("allocation_source_type") or "ledger_account")
    if line.get("type") != AccountType.ASSET or source_type != "ledger_account" or basis is None:
        return None
    cost_basis = to_money(Decimal(str(basis["cost_basis"])))
    if cost_basis <= Decimal("0.00") or amount <= Decimal("0.00"):
        return None
    invested = min(amount, cost_basis)
    return invested, max(to_money(amount - invested), Decimal("0.00"))


def portfolio_market_adjustment_lines_from_basis(
    basis_by_account: dict[UUID, dict[str, Any]],
    *,
    asset_lines: Sequence[dict[str, Any]],
    target_currency: str,
) -> list[dict[str, Any]]:
    """Build the market-value adjustment lines from the portfolio basis and the ledger asset lines."""
    ledger_by_account = {line["account_id"]: Decimal(str(line["amount"])) for line in asset_lines}
    adjustment_lines: list[dict[str, Any]] = []
    for account_id, basis in basis_by_account.items():
        market_value = Decimal(str(basis["market_value"]))
        ledger_value = ledger_by_account.get(account_id, Decimal("0"))
        cost_basis = Decimal(str(basis["cost_basis"]))
        if "booked_on_list_date" in basis:
            replaced = basis["booked_on_list_date"]
        elif basis.get("securities_only"):
            replaced = ledger_value
        else:
            # An account that holds cash too: only what was paid for the holdings is replaced (#3400).
            replaced = min(max(ledger_value, Decimal("0")), cost_basis)
        adjustment = to_money(market_value - replaced)
        if adjustment == Decimal("0.00"):
            continue

        adjustment_lines.append(
            {
                "account_id": account_id,
                "name": f"{basis['account_name']} market valuation adjustment",
                "type": AccountType.ASSET,
                "parent_id": basis["account_parent_id"],
                "amount": adjustment,
                "provenance": "derived",
                "source_currency": _single_source_currency(basis["source_currencies"], target_currency),
                "allocation_asset_class": "public_equity",
                "allocation_liquidity_class": ManualValuationLiquidityClass.LIQUID.value,
                "allocation_source_type": "portfolio_market_adjustment",
            }
        )

    adjustment_lines.sort(key=lambda line: line["name"].lower())
    return adjustment_lines
