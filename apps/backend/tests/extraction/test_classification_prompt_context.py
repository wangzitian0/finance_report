"""What a classify run reads of the user's accounts, and what asks the model again (#3508)."""

from __future__ import annotations

from src.extraction import RunActorKind, RunHints, RunKind, RunTrigger, create_run
from src.extraction.extension.statement_classification_run import _build_statement_context
from src.extraction.orm.bank_custody_binding import BankCustodyBinding
from src.ledger import AccountNature, AccountType
from src.ledger.orm.account import Account
from src.reconciliation.extension import transaction_classification as classification
from src.reconciliation.extension.prompts import classification as templates
from tests.extraction._statement_run_helpers import make_run_statement


def _account(user_id, name: str, kind: AccountType, **extra) -> Account:
    return Account(user_id=user_id, name=name, type=kind, currency="SGD", **extra)


async def _digest(db, user_id) -> str:
    statement = await make_run_statement(db, type("User", (), {"id": user_id}))
    run = await create_run(
        db,
        statement_id=statement.id,
        user_id=user_id,
        kind=RunKind.CLASSIFY,
        actor_kind=RunActorKind.USER,
        trigger=RunTrigger.RERUN,
        hints=RunHints(),
    )
    return run.prompt_digest


async def test_the_context_holds_the_users_own_accounts_with_their_confirmed_nature(db, test_user) -> None:
    uid = test_user.id
    bank = _account(uid, "Bank - DBS 1234", AccountType.ASSET, nature=AccountNature.CASH)
    db.add_all(
        [
            bank,
            _account(uid, "Card", AccountType.LIABILITY, nature=None, suggested_nature=AccountNature.CREDIT_CARD),
            _account(uid, "Processing", AccountType.ASSET, is_system=True, nature=AccountNature.CASH_IN_TRANSIT),
            _account(uid, "Closed", AccountType.ASSET, is_active=False),
            _account(uid, "Expense - Dining", AccountType.EXPENSE),
        ]
    )
    await db.flush()
    db.add(BankCustodyBinding(user_id=uid, institution="DBS", account_last4="1234", currency="SGD", account_id=bank.id))
    await db.commit()
    statement = await make_run_statement(db, test_user)

    context = await _build_statement_context(db, statement, uid)

    # Own accounts are the active asset and liability accounts that the user keeps: no system account, and a
    # suggested nature that nobody confirmed is not sent.
    assert templates.own_account_data(context.own_accounts) == [
        {"account": "DBS *1234", "type": "ASSET", "currency": "SGD", "nature": "cash"},
        {"account": "Card", "type": "LIABILITY", "currency": "SGD"},
    ]


async def test_a_changed_chart_or_category_table_asks_the_model_again(db, test_user, monkeypatch) -> None:
    uid = test_user.id
    loan = _account(uid, "Home loan", AccountType.LIABILITY)
    db.add(loan)
    await db.commit()

    first = await _digest(db, uid)
    assert await _digest(db, uid) == first

    loan.nature = AccountNature.MORTGAGE
    await db.commit()
    confirmed = await _digest(db, uid)
    assert confirmed != first

    loan.name = "Flat loan"
    await db.commit()
    renamed = await _digest(db, uid)
    assert renamed != confirmed

    monkeypatch.setattr(templates, "category_table_block", lambda _catalog: "another table")
    assert await _digest(db, uid) != renamed


async def test_the_accounts_of_the_new_categories_are_created_with_their_nature(db, test_user) -> None:
    for name, nature in (
        ("INTEREST_EXPENSE", AccountNature.INTEREST_EXPENSE),
        ("INCOME_TAX", AccountNature.OPERATING_EXPENSE),
    ):
        account = await classification._resolve_category_account(
            db, test_user.id, classification.TransactionCategory(name), "SGD"
        )
        assert (account.type, account.nature) == (AccountType.EXPENSE, nature)
