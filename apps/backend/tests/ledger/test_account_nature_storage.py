"""#3508 slice 1: an account stores what it is, every path that creates one states it, and nothing overwrites it."""

from __future__ import annotations

import ast
import inspect
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.book import settle_accounts
from src.book.base.categories import CATEGORIES, Category
from src.extraction import create_statement_account_from_confirmation
from src.extraction.extension import custody_binding, review_queue
from src.ledger import (
    ACCOUNT_TYPE_BY_NATURE,
    AccountNature,
    AccountType,
    account_service,
    get_or_create_processing_account,
)
from src.ledger.orm.account import Account
from src.portfolio import InvestmentAccountingService, PositionService
from src.portfolio.extension.accounting import InvestmentAccountingService as AccountingService
from src.portfolio.orm.portfolio import ManagedPosition
from src.pricing import ManualValuationComponentType, ManualValuationLiquidityClass
from src.pricing.extension.manual import record_manual_valuation
from tests._support.portfolio_fixtures import _make_atomic_position
from tests.api._statement_router_fixtures import add_statement, add_txn
from tests.integration.test_user_case_journeys import _bank_csv, _get, _upload

SRC = Path(__file__).resolve().parents[2] / "src"
DAY = date(2026, 5, 1)


@pytest.mark.parametrize("column", ["nature", "suggested_nature"])
async def test_the_database_accepts_a_nature_only_on_its_own_account_type(db: AsyncSession, test_user, column):
    accepted: set[tuple[AccountNature | None, AccountType]] = set()
    for nature in (None, *AccountNature):
        for account_type in AccountType:
            try:
                async with db.begin_nested():
                    db.add(
                        Account(
                            user_id=test_user.id,
                            name=f"{column}-{nature}-{account_type.value}",
                            type=account_type,
                            currency="SGD",
                            **{column: nature},
                        )
                    )
            except IntegrityError as exc:
                assert f"ck_accounts_{column}_matches_type" in str(exc)
            else:
                accepted.add((nature, account_type))

    unclassified = {(None, account_type) for account_type in AccountType}
    assert accepted == unclassified | {(nature, ACCOUNT_TYPE_BY_NATURE[nature]) for nature in AccountNature}


async def test_a_stored_nature_reads_back_as_the_enum(db: AsyncSession, test_user):
    account = Account(
        user_id=test_user.id,
        name="Cash",
        type=AccountType.ASSET,
        currency="SGD",
        nature=AccountNature.CASH,
        suggested_nature=AccountNature.OTHER_ASSET,
    )
    db.add(account)
    await db.commit()
    account_id = account.id
    db.expunge_all()  # read the row from the database, not from the session

    stored = await db.get(Account, account_id)
    assert (stored.nature, stored.suggested_nature) == (AccountNature.CASH, AccountNature.OTHER_ASSET)


@pytest.mark.no_db
def test_every_account_row_built_in_the_backend_states_its_nature():
    """A new ``Account(...)`` call site cannot leave the nature out."""
    calls = [
        (path.relative_to(SRC).as_posix(), node.lineno, {keyword.arg for keyword in node.keywords})
        for path in sorted(SRC.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Account"
    ]
    assert len(calls) >= 5, "the scan found no constructor, so it guards nothing"
    assert [(path, line) for path, line, keywords in calls if "nature" not in keywords] == []


@pytest.mark.no_db
@pytest.mark.parametrize(
    "constructor",
    [
        account_service.create_account,
        account_service.get_or_create_default_account,
        account_service.get_or_create_named_account,
        account_service._get_or_create_system_equity_account,
        review_queue.get_or_create_account,
        AccountingService._resolve_default_account,
    ],
    ids=lambda function: function.__qualname__,
)
def test_every_account_constructor_takes_the_nature_without_a_default(constructor):
    parameter = inspect.signature(constructor).parameters["nature"]
    assert (parameter.kind, parameter.default) == (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.empty)


async def _natures(db: AsyncSession, user_id) -> dict[tuple[str, str], str | None]:
    rows = (await db.execute(select(Account).where(Account.user_id == user_id))).scalars()
    return {(a.name, a.currency): None if a.nature is None else a.nature.value for a in rows}


async def _statement_custody(db: AsyncSession, user_id, institution: str, last4: str) -> UUID:
    statement = await add_statement(
        db, user_id, f"nature-{institution}", institution=institution, account_last4=last4, currency="SGD"
    )
    await add_txn(db, statement, txn_date=DAY, description="Coffee", amount=Decimal("5.00"), direction="OUT")
    await create_statement_account_from_confirmation(db, statement, user_id, settle_accounts=settle_accounts)
    return statement.account_id


async def test_every_automation_path_states_what_it_creates(db: AsyncSession, test_user):
    """One chart built by automation alone; the expected nature of each account is written out by hand."""
    uid = test_user.id

    await account_service.get_or_create_opening_balance_equity_account(db, uid, "SGD")
    await account_service.get_or_create_unexplained_gap_equity_account(db, uid, "SGD")
    await get_or_create_processing_account(db, uid, currency="SGD")
    for is_gain in (True, False):
        await account_service.get_or_create_fx_gain_loss_account(db, user_id=uid, base_currency="SGD", is_gain=is_gain)

    db.add(_make_atomic_position(uid, asset_identifier="HELD", broker="Moomoo", snapshot_date=DAY))
    await db.flush()
    await PositionService().reconcile_positions(db, uid)

    portfolio = InvestmentAccountingService()
    trade = {"user_id": uid, "asset_identifier": "ACME", "currency": "SGD", "base_currency": "SGD"}
    await portfolio.record_trade(
        db, side="BUY", transaction_date=DAY, quantity=Decimal("10"), unit_price=Decimal("10.00"), **trade
    )
    await portfolio.record_trade(
        db, side="SELL", transaction_date=DAY, quantity=Decimal("5"), unit_price=Decimal("12.00"), **trade
    )
    await portfolio.record_holding_dividend(
        db,
        user_id=uid,
        ticker="ACME",
        payment_date=DAY,
        amount=Decimal("100.00"),
        withholding_tax=Decimal("10.00"),
        currency="SGD",
        base_currency="SGD",
    )

    await _statement_custody(db, uid, "DBS", "1234")
    await _statement_custody(db, uid, "Amex Credit Card", "5678")
    for institution, last4, account_type in (
        ("UOB", "1111", AccountType.ASSET),
        ("Citi Card", "2222", AccountType.LIABILITY),
    ):
        await custody_binding.resolve_bank_custody_account(
            db, user_id=uid, institution=institution, account_last4=last4, currency="SGD", account_type=account_type
        )
    nameless = await add_statement(db, uid, "nature-nameless", institution="", account_last4=None, currency="SGD")
    await review_queue.resolve_secondary_currency_custody_account(db, statement=nameless, user_id=uid, currency="USD")

    home = Account(user_id=uid, name="Home", type=AccountType.ASSET, currency="SGD")
    db.add(home)
    await db.flush()
    await record_manual_valuation(
        db,
        uid,
        component_type=ManualValuationComponentType.PROPERTY_VALUE,
        liquidity_class=ManualValuationLiquidityClass.ILLIQUID,
        as_of=DAY,
        value=Decimal("1000.00"),
        currency="SGD",
        source="Home",
        target_account_id=home.id,
        base_currency="SGD",
    )

    assert await _natures(db, uid) == {
        ("Opening Balance Equity", "SGD"): "opening_balance",
        ("Unexplained Statement Gap Equity", "SGD"): "unexplained_gap",
        ("Processing", "SGD"): "cash_in_transit",
        ("Realized FX Gain", "SGD"): "fx_gain",
        ("Realized FX Loss", "SGD"): "fx_loss",
        ("Moomoo", "SGD"): "listed_security",
        ("Brokerage Cash (SGD)", "SGD"): "cash",
        ("Brokerage Investments (SGD)", "SGD"): "listed_security",
        ("Realized Capital Gains (SGD)", "SGD"): "investment_gain",
        ("Dividend Income (SGD)", "SGD"): "dividend_income",
        ("Dividend Withholding Tax (SGD)", "SGD"): "withholding_tax",
        ("DBS ••1234", "SGD"): None,  # a heuristic picked bank or card, so a person confirms
        ("Amex Credit Card ••5678", "SGD"): None,  # a heuristic picked bank or card, so a person confirms
        ("UOB ••1111", "SGD"): None,  # a heuristic picked bank or card, so a person confirms
        ("Citi Card ••2222", "SGD"): None,  # a heuristic picked bank or card, so a person confirms
        ("Statement Account (USD)", "USD"): None,  # a heuristic picked bank or card, so a person confirms
        ("Home", "SGD"): None,  # typed by the user
        ("Valuation Adjustment Reserve", "SGD"): "valuation_reserve",
    }
    # What the statement heuristic picked is only a suggestion.
    suggestions = {
        (a.name, a.currency): a.suggested_nature.value
        for a in (
            await db.execute(select(Account).where(Account.user_id == uid, Account.code.like("AUTO-%")))
        ).scalars()
        if a.suggested_nature is not None
    }
    assert suggestions == {
        ("DBS ••1234", "SGD"): "cash",
        ("Amex Credit Card ••5678", "SGD"): "credit_card",
        ("UOB ••1111", "SGD"): "cash",
        ("Citi Card ••2222", "SGD"): "credit_card",
    }
    nameless_account = await db.scalar(
        select(Account).where(Account.user_id == uid, Account.name == "Statement Account (USD)")
    )
    assert (nameless_account.nature, nameless_account.suggested_nature) == (None, AccountNature.CASH)


async def test_category_accounts_take_the_nature_of_their_category(client, db: AsyncSession, test_user):
    """A person names each category that has an account of its own, one row each."""
    spoken = [category for category in Category if CATEGORIES[category].account]
    rows = [
        ("2026-01-05", f"ROW {number}", "", "1.00")
        if CATEGORIES[category].type is AccountType.INCOME
        else ("2026-01-05", f"ROW {number}", "1.00", "")
        for number, category in enumerate(spoken)
    ]
    closing = Decimal("1000.00") + sum(Decimal(row[3] or "0") - Decimal(row[2] or "0") for row in rows)
    content = _bank_csv("2026-01-01", "2026-01-31", "1000.00", f"{closing:.2f}", rows)
    statement = await _upload(client, "categories.csv", content, "DBS")
    listed = (await _get(client, f"/book/rows?statement_id={statement}"))["items"]
    events = {row["text"]: row["event_id"] for row in listed}
    for number, category in enumerate(spoken):
        about = f"event {events[f'ROW {number}']}"
        said = await client.put("/book/judgements", json={"about": about, "category": category.value})
        assert said.status_code == 204, said.text

    natures = {name: nature for (name, _currency), nature in (await _natures(db, test_user.id)).items()}
    assert {
        name: nature for name, nature in natures.items() if name.startswith(("Income", "Expense", "Loans", "Inv"))
    } == {
        "Income - Salary": "operating_income",
        "Income - Sales": "operating_income",
        "Income - Grants and Donations": "operating_income",
        "Income - Interest": "interest_income",
        "Income - Investment": "investment_gain",
        "Income - Refunds": "operating_income",
        "Income - Other": "operating_income",
        "Expense - Dining": "operating_expense",
        "Expense - Groceries": "operating_expense",
        "Expense - Transport": "operating_expense",
        "Expense - Housing": "operating_expense",
        "Expense - Utilities": "operating_expense",
        "Expense - Shopping": "operating_expense",
        "Expense - Healthcare": "operating_expense",
        "Expense - Entertainment": "operating_expense",
        "Expense - Travel": "operating_expense",
        "Expense - Education": "operating_expense",
        "Expense - Insurance": "operating_expense",
        "Expense - Fees": "operating_expense",
        "Expense - Memberships": "operating_expense",
        "Expense - Office and Services": "operating_expense",
        "Expense - Customer Returns": "operating_expense",
        "Expense - Interest": "interest_expense",
        "Expense - Income Tax": "operating_expense",
        "Expense - Other": "operating_expense",
        "Loans Payable (SGD)": "loan",
        "Investments (SGD)": "listed_security",
        # What the rows were before the person named them.
        "Expense - To Confirm": "operating_expense",
        "Income - To Confirm": "operating_income",
    }


async def test_automation_never_classifies_an_account_it_reuses(db: AsyncSession, test_user):
    uid = test_user.id
    mine = [
        Account(
            user_id=uid,
            name="DBS ••1234",
            code="AUTO-BANK",
            type=AccountType.ASSET,
            currency="SGD",
        ),
        Account(user_id=uid, name="Expense - Dining", type=AccountType.EXPENSE, currency="SGD"),
        Account(
            user_id=uid,
            name="Opening Balance Equity",
            code="3199",
            type=AccountType.EQUITY,
            currency="SGD",
            is_system=True,
        ),
    ]
    db.add_all(mine)
    await db.commit()

    await _statement_custody(db, uid, "DBS", "1234")
    dining = await _dining(db, uid)
    opening = await account_service.get_or_create_opening_balance_equity_account(db, uid, "SGD")

    assert (dining.id, opening.id) == (mine[1].id, mine[2].id)
    natures = await _natures(db, uid)
    assert natures == {
        ("DBS ••1234", "SGD"): None,
        ("Expense - Dining", "SGD"): None,
        ("Opening Balance Equity", "SGD"): None,
    }


async def test_a_child_never_takes_the_nature_of_its_parent(db: AsyncSession, test_user):
    parent = await account_service.create_account(
        db,
        test_user.id,
        account_service.AccountCreate(name="Banks", type=AccountType.ASSET),
        nature=AccountNature.CASH,
    )
    child = await account_service.create_account(
        db,
        test_user.id,
        account_service.AccountCreate(name="Sub account", type=AccountType.ASSET, parent_id=parent.id),
        nature=None,
    )
    assert (parent.nature, child.nature) == (AccountNature.CASH, None)


async def test_the_next_statement_cash_skips_an_account_that_a_person_relabelled(db: AsyncSession, test_user):
    relabelled = Account(
        user_id=test_user.id,
        name="DBS ••1234",
        code="AUTO-BANK",
        type=AccountType.ASSET,
        currency="SGD",
        nature=AccountNature.FUND,
    )
    db.add(relabelled)
    await db.commit()

    received = await _statement_custody(db, test_user.id, "DBS", "1234")

    named = (await db.execute(select(Account).where(Account.name == "DBS ••1234"))).scalars().all()
    assert {(a.id == relabelled.id, a.id == received, a.nature, a.suggested_nature) for a in named} == {
        (True, False, AccountNature.FUND, None),
        (False, True, None, AccountNature.CASH),
    }


async def test_a_broker_account_confirmed_as_a_fund_still_receives_the_import(db: AsyncSession, test_user):
    fund = Account(
        user_id=test_user.id,
        name="Moomoo",
        code="AUTO-ASSET",
        type=AccountType.ASSET,
        currency="SGD",
        nature=AccountNature.FUND,
    )
    db.add(fund)
    db.add(_make_atomic_position(test_user.id, asset_identifier="HELD", broker="Moomoo", snapshot_date=DAY))
    await db.commit()

    await PositionService().reconcile_positions(db, test_user.id)

    held = await db.execute(select(ManagedPosition.account_id).where(ManagedPosition.user_id == test_user.id))
    assert held.scalars().all() == [fund.id]
    assert await _natures(db, test_user.id) == {("Moomoo", "SGD"): "fund"}


async def _dining(db, user_id):
    """The account that the book takes for a movement of dining."""
    definition = CATEGORIES[Category.DINING]
    return await account_service.get_or_create_default_account(
        db,
        user_id=user_id,
        account_type=definition.type,
        currency="SGD",
        name=definition.account,
        nature=definition.nature,
    )


async def _brokerage_investments(db, user_id):
    return await InvestmentAccountingService()._resolve_default_account(
        db,
        user_id=user_id,
        account_type=AccountType.ASSET,
        code="1210",
        name="Brokerage Investments (SGD)",
        currency="SGD",
        nature=AccountNature.LISTED_SECURITY,
    )


async def _fx_gain(db, user_id):
    return await account_service.get_or_create_fx_gain_loss_account(
        db, user_id=user_id, base_currency="SGD", is_gain=True
    )


async def _unbound_statement_cash(db, user_id):
    return await custody_binding.get_or_create_custody_account(
        db,
        user_id=user_id,
        institution="DBS",
        account_last4="1234",
        currency="SGD",
        account_type=AccountType.ASSET,
        description="Statement account",
    )


async def _new_binding(db, user_id):
    return await custody_binding.resolve_bank_custody_account(
        db, user_id=user_id, institution="DBS", account_last4="1234", currency="SGD", account_type=AccountType.ASSET
    )


async def _card_spending(db, user_id):
    return await custody_binding.get_or_create_custody_account(
        db,
        user_id=user_id,
        institution="Citi Card",
        account_last4="2222",
        currency="SGD",
        account_type=AccountType.LIABILITY,
        description="Statement account",
    )


_DINING = ("Expense - Dining", None, AccountType.EXPENSE)
_1210 = ("Fixed Deposit", "1210", AccountType.ASSET)
_FX = ("Realized FX Gain", "4320", AccountType.INCOME)
_DBS = ("DBS ••1234", "AUTO-BANK", AccountType.ASSET)
_CARD = ("Citi Card ••2222", "AUTO-CARD", AccountType.LIABILITY)


@pytest.mark.parametrize(
    ("lookup", "existing", "confirmed", "reused"),
    [
        (_dining, _DINING, AccountNature.INVESTMENT_FEE, False),
        (_dining, _DINING, AccountNature.OPERATING_EXPENSE, True),
        (_dining, _DINING, None, True),
        (_brokerage_investments, _1210, AccountNature.CASH, False),
        (_brokerage_investments, _1210, AccountNature.FUND, True),
        (_brokerage_investments, _1210, None, True),
        (_fx_gain, _FX, AccountNature.OPERATING_INCOME, False),
        (_fx_gain, _FX, None, True),
        (_unbound_statement_cash, _DBS, AccountNature.FUND, False),
        (_unbound_statement_cash, _DBS, None, True),
        (_new_binding, _DBS, AccountNature.FUND, False),
        (_new_binding, _DBS, AccountNature.CASH, True),
        (_card_spending, _CARD, AccountNature.LOAN, False),
        (_card_spending, _CARD, None, True),
    ],
)
async def test_a_lookup_skips_an_account_whose_confirmed_nature_conflicts(
    db: AsyncSession, test_user, lookup, existing, confirmed, reused
):
    name, code, account_type = existing
    mine = Account(user_id=test_user.id, name=name, code=code, type=account_type, currency="SGD", nature=confirmed)
    db.add(mine)
    await db.commit()

    first = await lookup(db, test_user.id)
    db.info.pop("_default_account_cache", None)  # the second lookup reads the database again
    second = await lookup(db, test_user.id)

    assert (first.id == mine.id, second.id == first.id) == (reused, True)
    assert mine.nature is confirmed
    total = (await db.execute(select(Account.id).where(Account.user_id == test_user.id))).all()
    assert len(total) == (1 if reused else 2)


async def test_a_bound_custody_account_wins_even_when_its_nature_differs(db: AsyncSession, test_user):
    bound = await _new_binding(db, test_user.id)
    (await db.get(Account, bound.id)).nature = AccountNature.FUND
    await db.commit()

    assert (await _new_binding(db, test_user.id)).id == bound.id
    assert (await _unbound_statement_cash(db, test_user.id)).id == bound.id


async def test_a_secondary_currency_preview_skips_the_account_that_creation_would_skip(db: AsyncSession, test_user):
    statement = await add_statement(db, test_user.id, "nature-preview", institution="", account_last4=None)
    db.add(
        Account(
            user_id=test_user.id,
            name="Statement Account (USD)",
            type=AccountType.ASSET,
            currency="USD",
            nature=AccountNature.OTHER_ASSET,
        )
    )
    await db.commit()

    preview = await review_queue.resolve_secondary_currency_custody_account(
        db, statement=statement, user_id=test_user.id, currency="USD", create_if_missing=False
    )

    assert preview is None
