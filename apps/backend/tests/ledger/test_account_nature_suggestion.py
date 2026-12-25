"""#3508 slice 5: code suggests a nature for an account that nobody has classified, and never confirms it."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.extraction.extension.custody_binding import resolve_bank_custody_account
from src.ledger import AccountNature, AccountType, account_service, suggest_account_nature
from src.ledger.orm.account import Account


@pytest.mark.parametrize(
    ("account_type", "name", "code", "expected"),
    [
        # The cash rule of the cash-flow statement.
        (AccountType.ASSET, "DBS Savings", None, AccountNature.CASH),
        (AccountType.ASSET, "Petty Cash", None, AccountNature.CASH),
        (AccountType.ASSET, "Everyday", "1010", AccountNature.CASH),
        (AccountType.ASSET, "Everyday", " bank-01 ", AccountNature.CASH),
        (AccountType.ASSET, "Everyday", "AUTO-BANK", AccountNature.CASH),
        # A securities code contradicts a cash-like name.
        (AccountType.ASSET, "Broker Cash Reserve", "1310", None),
        (AccountType.ASSET, "Flat", None, None),
        # A name proves nothing about another account type.
        (AccountType.LIABILITY, "Bank loan", None, None),
        (AccountType.LIABILITY, "Visa", None, None),
        (AccountType.INCOME, "Bank interest", None, None),
        (AccountType.EXPENSE, "Bank charges", None, None),
        # A person can give an equity account one nature only.
        (AccountType.EQUITY, "Capital", None, AccountNature.OWNER_EQUITY),
    ],
)
def test_code_suggests_a_nature_only_where_there_is_evidence(account_type, name, code, expected):
    assert suggest_account_nature(account_type=account_type, name=name, code=code) is expected


@pytest.mark.parametrize(
    ("account_type", "code", "expected"),
    [
        (AccountType.ASSET, None, AccountNature.CASH),
        (AccountType.LIABILITY, None, AccountNature.CREDIT_CARD),
        (AccountType.ASSET, "1310", None),
        (AccountType.LIABILITY, "1310", None),
    ],
)
def test_a_bank_statement_of_the_account_is_evidence(account_type, code, expected):
    suggested = suggest_account_nature(account_type=account_type, name="Plain", code=code, custody_bound=True)

    assert suggested is expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"name": "DBS Savings", "type": "ASSET"}, (None, "cash")),
        ({"name": "Capital", "type": "EQUITY"}, (None, "owner_equity")),
        ({"name": "Visa", "type": "LIABILITY"}, (None, None)),
        ({"name": "DBS Savings", "type": "ASSET", "nature": "other_asset"}, ("other_asset", None)),
    ],
)
async def test_a_new_account_of_a_person_gets_the_suggestion_and_no_confirmation(
    client: AsyncClient, payload, expected
):
    created = await client.post("/accounts", json=payload)

    assert created.status_code == 201, created.text
    assert (created.json()["nature"], created.json()["suggested_nature"]) == expected


async def test_an_account_that_code_creates_without_a_nature_gets_the_suggestion(db: AsyncSession, test_user):
    account = await account_service.get_or_create_default_account(
        db,
        user_id=test_user.id,
        account_type=AccountType.ASSET,
        currency="SGD",
        name="Cash on hand",
        nature=None,
    )

    assert (account.nature, account.suggested_nature) == (None, AccountNature.CASH)


@pytest.mark.parametrize(
    ("account_type", "expected"),
    [(AccountType.ASSET, AccountNature.CASH), (AccountType.LIABILITY, AccountNature.CREDIT_CARD)],
)
async def test_binding_a_statement_to_an_unclassified_account_only_suggests(
    db: AsyncSession, test_user, account_type, expected
):
    account = Account(user_id=test_user.id, name="Plain", type=account_type, currency="SGD")
    db.add(account)
    await db.flush()

    await resolve_bank_custody_account(
        db,
        user_id=test_user.id,
        institution="DBS",
        account_last4="1234",
        currency="SGD",
        account_id=account.id,
        account_type=account_type,
    )
    await db.refresh(account)

    assert (account.nature, account.suggested_nature) == (None, expected)


async def test_binding_a_statement_keeps_what_a_person_confirmed(db: AsyncSession, test_user):
    account = Account(
        user_id=test_user.id,
        name="Plain",
        type=AccountType.ASSET,
        currency="SGD",
        nature=AccountNature.OTHER_ASSET,
    )
    db.add(account)
    await db.flush()

    await resolve_bank_custody_account(
        db,
        user_id=test_user.id,
        institution="DBS",
        account_last4="1234",
        currency="SGD",
        account_id=account.id,
    )
    await db.refresh(account)

    assert (account.nature, account.suggested_nature) == (AccountNature.OTHER_ASSET, None)
