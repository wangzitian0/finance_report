"""#3508 slice 1: an account stores what it is, every path that creates one states it, and nothing overwrites it."""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction import TransactionDirection
from src.extraction.extension import custody_binding, review_queue
from src.ledger import (
    ACCOUNT_TYPE_BY_NATURE,
    AccountNature,
    AccountType,
    account_service,
    get_or_create_processing_account,
)
from src.ledger.orm.account import Account
from src.ledger.orm.journal import JournalLine
from src.portfolio import InvestmentAccountingService, PositionService
from src.portfolio.extension.accounting import InvestmentAccountingService as AccountingService
from src.portfolio.orm.portfolio import ManagedPosition
from src.pricing import ManualValuationComponentType, ManualValuationLiquidityClass
from src.pricing.extension.manual import record_manual_valuation
from src.reconciliation.extension import auto_fill, transaction_classification as classification
from src.reconciliation.extension.adjustment import apply_reconciliation_adjustment
from tests._support.portfolio_fixtures import _make_atomic_position
from tests.api._statement_router_fixtures import add_statement, add_txn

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
        classification._get_default_account,
        auto_fill._get_or_create_default_counter_account,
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


async def _statement_custody(db: AsyncSession, user_id, institution: str, last4: str) -> None:
    statement = await add_statement(
        db, user_id, f"nature-{institution}", institution=institution, account_last4=last4, currency="SGD"
    )
    await add_txn(db, statement, txn_date=DAY, description="Coffee", amount=Decimal("5.00"), direction="OUT")
    assert await auto_fill.auto_fill_default_statement_dispositions(db, statement, user_id) == 1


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

    for currency, bank_balance in (("SGD", Decimal("100.02")), ("USD", Decimal("99.98"))):
        bank = Account(user_id=uid, name=f"Rounding Bank {currency}", type=AccountType.ASSET, currency=currency)
        db.add(bank)
        await db.flush()
        await apply_reconciliation_adjustment(
            db,
            account=bank,
            base_currency="SGD",
            bank_balance=bank_balance,
            book_balance=Decimal("100.00"),
            threshold=Decimal("0.05"),
            fx_rate=None if currency == "SGD" else Decimal("1.35"),
            entry_date=DAY,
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
        ("General Expense (SGD)", "SGD"): None,  # a fallback: code does not know what it holds
        ("Home", "SGD"): None,  # typed by the user
        ("Valuation Adjustment Reserve", "SGD"): "valuation_reserve",
        ("Rounding Bank SGD", "SGD"): None,
        ("Rounding Bank USD", "USD"): None,
        ("BankRoundingDifference", "SGD"): "operating_income",
        ("BankRoundingDifference", "USD"): "operating_expense",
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


async def test_category_accounts_take_the_nature_of_their_category(db: AsyncSession, test_user):
    uid = test_user.id
    for category in classification.CATEGORY_ACCOUNTS:
        await classification._resolve_category_account(db, uid, category, "SGD")
    for category in classification.BALANCE_SHEET_ACCOUNTS:
        await classification._balance_sheet_account(db, uid, category, "SGD")
    for direction in TransactionDirection:
        await classification._general_account(db, uid, SimpleNamespace(direction=direction, currency="SGD"))
    # Auto-fill books a balance-sheet category on its own path.
    for category, currency in (("LOAN_PRINCIPAL", "EUR"), ("INVESTMENT_TRADE", "GBP")):
        suggestion = classification.ClassificationSuggestion(
            atomic_txn_id=uid, category=category, confidence=90, account_id=None, applied=True
        )
        txn = SimpleNamespace(direction=TransactionDirection.OUT, currency=currency, txn_date=DAY, amount=Decimal("1"))
        assert await auto_fill._balance_sheet_disposition_for(db, uid, txn, suggestion) is not None

    assert {name: nature for (name, _currency), nature in (await _natures(db, uid)).items()} == {
        "Income - Salary": "operating_income",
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
        "Expense - Interest": "interest_expense",
        "Expense - Income Tax": "operating_expense",
        "Expense - Other": "operating_expense",
        "Loans Payable (SGD)": "loan",
        "Investments (SGD)": "listed_security",
        "Loans Payable (EUR)": "loan",
        "Investments (GBP)": "listed_security",
        "General Income (SGD)": None,
        "General Expense (SGD)": None,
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
    dining = await classification._resolve_category_account(db, uid, classification.TransactionCategory.DINING, "SGD")
    opening = await account_service.get_or_create_opening_balance_equity_account(db, uid, "SGD")

    assert (dining.id, opening.id) == (mine[1].id, mine[2].id)
    natures = await _natures(db, uid)
    assert natures == {
        ("DBS ••1234", "SGD"): None,
        ("Expense - Dining", "SGD"): None,
        ("Opening Balance Equity", "SGD"): None,
        ("General Expense (SGD)", "SGD"): None,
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


async def _posted(db: AsyncSession, account_id) -> list[tuple[str, Decimal]]:
    rows = await db.execute(
        select(JournalLine.direction, JournalLine.amount).where(JournalLine.account_id == account_id)
    )
    return [(direction.value, amount) for direction, amount in rows]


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

    await _statement_custody(db, test_user.id, "DBS", "1234")

    named = (await db.execute(select(Account).where(Account.name == "DBS ••1234"))).scalars().all()
    received = {(a.id == relabelled.id, a.nature, a.suggested_nature): await _posted(db, a.id) for a in named}
    assert received == {
        (True, AccountNature.FUND, None): [],
        (False, None, AccountNature.CASH): [("CREDIT", Decimal("5.00"))],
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
    return await classification._resolve_category_account(db, user_id, classification.TransactionCategory.DINING, "SGD")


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


@pytest.mark.parametrize(
    ("confirmed", "accounts"),
    [
        (None, [("INCOME", "operating_income")]),
        ("investment_gain", [("INCOME", "investment_gain"), ("EXPENSE", "operating_expense")]),
    ],
)
async def test_one_rounding_account_takes_both_directions_unless_a_person_relabelled_it(
    db: AsyncSession, test_user, confirmed, accounts
):
    bank = Account(user_id=test_user.id, name="Rounding Bank", type=AccountType.ASSET, currency="SGD")
    db.add(bank)
    await db.commit()

    async def adjust(bank_balance: str):
        return await apply_reconciliation_adjustment(
            db,
            account=bank,
            base_currency="SGD",
            bank_balance=Decimal(bank_balance),
            book_balance=Decimal("100.00"),
            threshold=Decimal("0.05"),
            entry_date=DAY,
        )

    await adjust("100.02")  # a gain creates the account
    if confirmed is not None:
        created = (await db.execute(select(Account).where(Account.name == "BankRoundingDifference"))).scalar_one()
        created.nature = AccountNature(confirmed)
        await db.commit()
    await adjust("99.98")  # then a loss

    found = await db.execute(select(Account).where(Account.name == "BankRoundingDifference").order_by(Account.type))
    assert sorted((a.type.value, a.nature.value) for a in found.scalars()) == sorted(accounts)
