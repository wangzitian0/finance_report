"""Account identity: automation never reuses an account that belongs to another purpose (#3508, slice 0)."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.book import settle_accounts
from src.extraction import create_statement_account_from_confirmation
from src.extraction.extension.custody_binding import resolve_bank_custody_account
from src.ledger import (
    AccountType,
    Direction,
    create_transfer_in_entry,
    create_transfer_out_entry,
    settle_fx_transfer_pair,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalLine
from src.portfolio import BrokeragePositionImportService, InvestmentAccountingService, PositionService
from src.portfolio.orm.portfolio import ManagedPosition
from src.reporting import generate_annualized_income_schedule
from tests._support.portfolio_fixtures import _make_atomic_position, _make_managed_position
from tests.api._statement_router_fixtures import add_statement, add_txn
from tests.db_lock_probe import backend_pid, backend_waits_for_a_lock

pytestmark = pytest.mark.asyncio

DAY = date(2026, 5, 1)


async def _account(db: AsyncSession, user_id, name: str, account_type=AccountType.ASSET, code: str | None = None):
    account = Account(user_id=user_id, name=name, code=code, type=account_type, currency="SGD")
    db.add(account)
    await db.flush()
    return account


async def _accounts_by_id(db: AsyncSession, user_id) -> dict:
    return {a.id: a for a in (await db.execute(select(Account).where(Account.user_id == user_id))).scalars()}


async def _credits(db: AsyncSession, account_id) -> list[Decimal]:
    return list(
        (
            await db.execute(
                select(JournalLine.amount).where(
                    JournalLine.account_id == account_id, JournalLine.direction == Direction.CREDIT
                )
            )
        ).scalars()
    )


async def _book_fx_gain(db: AsyncSession, user_id) -> None:
    """A transfer pair that arrives with 7.00 more in the base currency than it left with."""
    source = await _account(db, user_id, "Source Bank")
    destination = await _account(db, user_id, "Destination Bank")
    out_entry = await create_transfer_out_entry(
        db, user_id, source.id, Decimal("100.00"), DAY, "out", currency="SGD", base_currency="SGD"
    )
    in_entry = await create_transfer_in_entry(
        db, user_id, destination.id, Decimal("107.00"), DAY, "in", currency="SGD", base_currency="SGD"
    )
    assert await settle_fx_transfer_pair(
        db, user_id=user_id, out_entry_id=out_entry.id, in_entry_id=in_entry.id, base_currency="SGD"
    )


async def _book_dividend(db: AsyncSession, user_id) -> None:
    broker = await _account(db, user_id, "Dividend Broker", code="AUTO-ASSET")
    db.add(_make_managed_position(user_id, broker.id, asset_identifier="ACME", acquisition_date=date(2026, 1, 1)))
    await db.flush()
    await InvestmentAccountingService().record_holding_dividend(
        db,
        user_id=user_id,
        ticker="ACME",
        payment_date=DAY,
        amount=Decimal("100.00"),
        currency="SGD",
        base_currency="SGD",
    )


@pytest.mark.parametrize(
    ("order", "existing"),
    [
        ((_book_fx_gain, _book_dividend), None),
        ((_book_dividend, _book_fx_gain), None),
        ((_book_dividend, _book_fx_gain), ("Realized FX Gain", "4210")),
        ((_book_fx_gain, _book_dividend), ("Realized FX Gain", "4210")),
        ((_book_fx_gain, _book_dividend), ("Rental Income", "4320")),
    ],
    ids=["fx-first", "dividend-first", "legacy-fx-row", "legacy-fx-row-fx-first", "users-own-4320"],
)
async def test_fx_gain_and_dividend_income_never_share_an_account(db: AsyncSession, test_user, order, existing):
    """AC-ledger: annualized dividends are the dividends, whatever was booked first."""
    existing_row = await _account(db, test_user.id, existing[0], AccountType.INCOME, existing[1]) if existing else None

    for book in order:
        await book(db, test_user.id)

    income = {a.name: a for a in (await _accounts_by_id(db, test_user.id)).values() if a.type is AccountType.INCOME}
    fx, dividend = income["Realized FX Gain"], income["Dividend Income (SGD)"]
    assert (await _credits(db, fx.id), await _credits(db, dividend.id)) == ([Decimal("7.00")], [Decimal("100.00")])
    if existing_row is not None and existing_row.name == "Realized FX Gain":
        assert fx.id == existing_row.id, "the legacy FX row keeps receiving FX gains"
    if existing_row is not None and existing_row.name == "Rental Income":
        assert await _credits(db, existing_row.id) == []
    schedule = await generate_annualized_income_schedule(
        db, test_user.id, as_of_date=DAY, include_restricted_holdings=False, currency="SGD"
    )
    assert (schedule.income.annualized_dividend, schedule.income.annualized_total) == (
        Decimal("100.00"),
        Decimal("107.00"),
    )


async def _import_broker_snapshot(db: AsyncSession, user_id, broker: str, asset: str = "ACME") -> None:
    db.add(_make_atomic_position(user_id, asset_identifier=asset, broker=broker, snapshot_date=DAY))
    await db.flush()
    await PositionService().reconcile_positions(db, user_id)


async def _statement_awaiting_custody(db: AsyncSession, user_id, institution: str, last4=None, account_id=None):
    statement = await add_statement(
        db,
        user_id,
        f"identity-{uuid4().hex}",
        account_id=account_id,
        institution=institution,
        account_last4=last4,
        currency="SGD",
    )
    await add_txn(db, statement, txn_date=DAY, description="Coffee", amount=Decimal("5.00"), direction="OUT")
    return statement


async def _confirmed_custody(db: AsyncSession, user_id, institution: str, last4=None, account_id=None) -> Account:
    statement = await _statement_awaiting_custody(db, user_id, institution, last4, account_id)
    await create_statement_account_from_confirmation(db, statement, user_id, settle_accounts=settle_accounts)
    return await db.get(Account, statement.account_id)


@pytest.mark.parametrize("bank_code", ["AUTO-BANK", None], ids=["imported-bank", "user-typed-bank"])
async def test_broker_import_never_takes_the_bank_account_of_the_same_name(db: AsyncSession, test_user, bank_code):
    bank = await _account(db, test_user.id, "DBS", code=bank_code)

    await _import_broker_snapshot(db, test_user.id, "DBS")

    position = await db.scalar(select(ManagedPosition).where(ManagedPosition.user_id == test_user.id))
    holder = await db.get(Account, position.account_id)
    assert (holder.id != bank.id, holder.name, holder.code) == (True, "DBS", "AUTO-ASSET")


async def test_broker_import_result_names_the_investment_account_beside_a_bank(db: AsyncSession, test_user):
    bank = await _account(db, test_user.id, "Moomoo", code="AUTO-BANK")
    service = BrokeragePositionImportService(position_reconciler=PositionService().reconcile_positions)

    result = await service.import_positions(
        db,
        user_id=test_user.id,
        payload={
            "institution": "Moomoo",
            "statement": {"period_end": "2026-05-01", "currency": "SGD"},
            "positions": [{"symbol": "ACME", "quantity": "1", "market_value": "10.00", "currency": "SGD"}],
        },
        source_document_id="identity-doc",
    )

    holder = await db.get(Account, result.account_id)
    assert (holder.id != bank.id, holder.code) == (True, "AUTO-ASSET")


async def test_statement_cash_never_takes_the_broker_account(db: AsyncSession, test_user):
    await _import_broker_snapshot(db, test_user.id, "Moomoo")
    broker = await db.scalar(select(Account).where(Account.user_id == test_user.id, Account.code == "AUTO-ASSET"))

    by_number = await _confirmed_custody(db, test_user.id, "Moomoo", "7788")
    by_mapping = await _confirmed_custody(db, test_user.id, "Moomoo", account_id=broker.id)

    assert (by_number.id != broker.id, by_number.code) == (True, "AUTO-BANK")
    # The same name that a confirmed brokerage statement gives its cash account.
    assert (by_mapping.id != broker.id, by_mapping.name, by_mapping.code) == (True, "Moomoo Cash", "AUTO-BANK")
    assert (await db.execute(select(JournalLine).where(JournalLine.account_id == broker.id))).first() is None


async def test_a_position_already_on_a_bank_account_is_updated_there_and_not_duplicated(db: AsyncSession, test_user):
    """Legacy data: an earlier import attached the position to the bank account of the same name."""
    bank = await _account(db, test_user.id, "DBS", code="AUTO-BANK")
    legacy = _make_managed_position(test_user.id, bank.id, asset_identifier="ACME", quantity=Decimal("3"))
    db.add(legacy)
    await db.flush()

    await _import_broker_snapshot(db, test_user.id, "DBS")

    positions = (
        (await db.execute(select(ManagedPosition).where(ManagedPosition.user_id == test_user.id))).scalars().all()
    )
    assert [(p.id, p.account_id, p.quantity) for p in positions] == [(legacy.id, bank.id, Decimal("100"))]
    assert len(await _accounts_by_id(db, test_user.id)) == 1


@pytest.mark.parametrize("name", ["OCBC ••9988", "OCBC *9988"])
async def test_every_custody_path_finds_an_account_named_in_either_format(db: AsyncSession, test_user, name):
    existing = await _account(db, test_user.id, name, code="AUTO-BANK")

    bound = await resolve_bank_custody_account(
        db, user_id=test_user.id, institution="OCBC", account_last4="9988", currency="SGD"
    )
    filled = await _confirmed_custody(db, test_user.id, "OCBC", "9988")

    assert (bound.id, filled.id) == (existing.id, existing.id)
    assert [a.id for a in (await _accounts_by_id(db, test_user.id)).values() if "9988" in a.name] == [existing.id]


async def test_new_custody_accounts_have_one_name_whichever_path_creates_them(db: AsyncSession, test_user):
    filled = await _confirmed_custody(db, test_user.id, "OCBC", "9988")
    bound = await resolve_bank_custody_account(
        db, user_id=test_user.id, institution="DBS", account_last4="2468", currency="SGD"
    )

    assert (filled.name, bound.name) == ("OCBC ••9988", "DBS ••2468")


async def test_custody_binding_does_not_adopt_a_user_account_or_another_identity(db: AsyncSession, test_user):
    typed = await _account(db, test_user.id, "DBS ••2468")
    other = await resolve_bank_custody_account(
        db, user_id=test_user.id, institution="OCBC", account_last4="9988", currency="SGD"
    )
    other.name = "POSB ••1111"
    await db.flush()

    first = await resolve_bank_custody_account(
        db, user_id=test_user.id, institution="DBS", account_last4="2468", currency="SGD"
    )
    second = await resolve_bank_custody_account(
        db, user_id=test_user.id, institution="POSB", account_last4="1111", currency="SGD"
    )

    assert first.id != typed.id
    assert second.id != other.id


async def test_a_statement_path_waits_for_an_open_custody_binding_of_the_same_identity(db_engine, test_user):
    sessions = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with sessions() as binding_session, sessions() as statement_session:
        bound = await resolve_bank_custody_account(
            binding_session, user_id=test_user.id, institution="DBS", account_last4="2468", currency="SGD"
        )
        statement = await _statement_awaiting_custody(statement_session, test_user.id, "DBS", "2468")
        pid = await backend_pid(statement_session)
        filling = asyncio.create_task(
            create_statement_account_from_confirmation(
                statement_session, statement, test_user.id, settle_accounts=settle_accounts
            )
        )
        waited = await backend_waits_for_a_lock(db_engine, pid)
        await binding_session.commit()
        await asyncio.wait_for(filling, timeout=10)
        await statement_session.commit()

    assert (waited, statement.account_id) == (True, bound.id)
    async with sessions() as check:
        names = (await check.execute(select(Account.name).where(Account.name.contains("2468")))).scalars().all()
    assert names == ["DBS ••2468"]
