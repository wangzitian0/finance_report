"""#3508 slice 1: migration 0086 adds the account nature and backfills only what code owns.

The rows are written at the previous revision, as production holds them, and the expected results are written by hand.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import src.counter.extension.sql
import src.identity.extension.sql
import src.orm_registry
import src.platform.extension.sql
from src.database import Base
from src.ledger import AccountNature

pytestmark = [pytest.mark.no_db]

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS = "0085_live_anchor_unique"
REVISION = "0086_account_nature"

# (key, name, code, type, currency, is_system, custody binding, expected nature, expected suggestion)
ROWS = [
    # System flags: a person cannot set them.
    ("processing", "Processing", "1199", "ASSET", "SGD", True, False, "cash_in_transit", None),
    ("opening", "Opening Balance Equity", "3199", "EQUITY", "SGD", True, False, "opening_balance", None),
    ("gap", "Unexplained Statement Gap Equity", "3198", "EQUITY", "SGD", True, False, "unexplained_gap", None),
    # Automation codes that have no other meaning.
    ("auto_bank", "DBS ••1234", "AUTO-BANK", "ASSET", "SGD", False, False, "cash", None),
    ("auto_card", "Amex ••5678", "AUTO-CARD", "LIABILITY", "SGD", False, False, "credit_card", None),
    ("auto_asset", "Moomoo", "AUTO-ASSET", "ASSET", "SGD", False, False, "listed_security", None),
    # A code that a person can type, together with the name that automation gives it.
    ("loans", "Loans Payable (SGD)", "2210", "LIABILITY", "SGD", False, False, "loan", None),
    ("investments", "Investments (USD)", "1310", "ASSET", "USD", False, False, "listed_security", None),
    ("brokerage", "Brokerage Investments (SGD)", "1210", "ASSET", "SGD", False, False, "listed_security", None),
    ("settlement", "Brokerage Cash (SGD)", "1120", "ASSET", "SGD", False, False, "cash", None),
    ("dividend", "Dividend Income (SGD)", "4210", "INCOME", "SGD", False, False, "dividend_income", None),
    ("gains", "Realized Capital Gains (SGD)", "4310", "INCOME", "SGD", False, False, "investment_gain", None),
    ("tax", "Dividend Withholding Tax (SGD)", "5240", "EXPENSE", "SGD", False, False, "withholding_tax", None),
    ("fx_gain", "Realized FX Gain", "4320", "INCOME", "SGD", False, False, "fx_gain", None),
    ("fx_gain_legacy", "Realized FX Gain", "4210", "INCOME", "SGD", False, False, "fx_gain", None),
    ("fx_loss", "Realized FX Loss", "5310", "EXPENSE", "SGD", False, False, "fx_loss", None),
    # Custody bindings: a bank statement proved what the account is.
    ("bound_bank", "My main account", None, "ASSET", "SGD", False, True, "cash", None),
    # A bound liability without the card code can be a loan, so a person has to confirm it.
    ("bound_card", "My blue card", "2001", "LIABILITY", "SGD", False, True, None, "credit_card"),
    ("bound_loan", "Home loan", None, "LIABILITY", "SGD", False, True, None, "credit_card"),
    ("bound_auto_card", "Citi ••2222", "AUTO-CARD", "LIABILITY", "SGD", False, True, "credit_card", None),
    ("bound_securities", "Custody", "1210", "ASSET", "SGD", False, True, None, None),
    # A person's own accounts that happen to use an automation code.
    ("own_2210", "Car Loan", "2210", "LIABILITY", "SGD", False, False, None, None),
    ("own_1210", "Fixed Deposit", "1210", "ASSET", "SGD", False, False, None, None),
    ("own_1199", "Petty things", "1199", "ASSET", "SGD", False, False, None, None),
    ("own_4210", "Rental Income", "4210", "INCOME", "SGD", False, False, None, None),
    ("other_currency_name", "Loans Payable (USD)", "2210", "LIABILITY", "SGD", False, False, None, None),
    # Names alone never confirm anything. Today's cash keyword rule may only suggest.
    ("keyword_name", "POSB Savings", None, "ASSET", "SGD", False, False, None, "cash"),
    ("keyword_prefix", "Wallet", " 1001 ", "ASSET", "SGD", False, False, None, "cash"),
    ("keyword_security", "Cash Management Fund", "AUTO-ASSET", "ASSET", "SGD", False, False, "listed_security", None),
    ("keyword_non_cash_code", "Bank shares", "1300", "ASSET", "SGD", False, False, None, None),
    ("keyword_liability", "Bank loan", None, "LIABILITY", "SGD", False, False, None, None),
    ("plain", "Condo", None, "ASSET", "SGD", False, False, None, None),
    # Names that only automation writes, on an account of its type and without a code.
    ("Income - Salary", "Income - Salary", None, "INCOME", "SGD", False, False, "operating_income", None),
    ("Income - Interest", "Income - Interest", None, "INCOME", "SGD", False, False, "interest_income", None),
    ("Income - Investment", "Income - Investment", None, "INCOME", "SGD", False, False, "investment_gain", None),
    ("Income - Refunds", "Income - Refunds", None, "INCOME", "SGD", False, False, "operating_income", None),
    ("Income - Other", "Income - Other", None, "INCOME", "SGD", False, False, "operating_income", None),
    ("Expense - Dining", "Expense - Dining", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Groceries", "Expense - Groceries", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Transport", "Expense - Transport", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Housing", "Expense - Housing", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Utilities", "Expense - Utilities", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Shopping", "Expense - Shopping", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Healthcare", "Expense - Healthcare", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    (
        "Expense - Entertainment",
        "Expense - Entertainment",
        None,
        "EXPENSE",
        "SGD",
        False,
        False,
        "operating_expense",
        None,
    ),
    ("Expense - Travel", "Expense - Travel", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Education", "Expense - Education", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Insurance", "Expense - Insurance", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Fees", "Expense - Fees", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("Expense - Other", "Expense - Other", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("rounding_gain", "BankRoundingDifference", None, "INCOME", "SGD", False, False, "operating_income", None),
    ("rounding_loss", "BankRoundingDifference", None, "EXPENSE", "SGD", False, False, "operating_expense", None),
    ("reserve", "Valuation Adjustment Reserve", None, "EQUITY", "SGD", False, False, "valuation_reserve", None),
    # The same names with a code, on another type, or one word off are a person's own accounts.
    ("coded_category", "Expense - Dining", "5100", "EXPENSE", "SGD", False, False, None, None),
    ("near_miss", "Expense - Dining out", None, "EXPENSE", "SGD", False, False, None, None),
    ("wrong_type", "Income - Salary", None, "EXPENSE", "SGD", False, False, None, None),
    ("reserve_wrong_type", "Valuation Adjustment Reserve", None, "ASSET", "SGD", False, False, None, None),
    ("general", "General Expense (SGD)", None, "EXPENSE", "SGD", False, False, None, None),
]


def _url(async_url: str, database: str) -> str:
    return make_url(async_url).set(database=database).render_as_string(hide_password=False)


def _alembic(database_url: str, *arguments: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, f"alembic failed:\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}"


@pytest_asyncio.fixture
async def scratch(test_database_url: str) -> AsyncIterator[dict[str, str]]:
    """Two empty databases: one for the migrations and one for the ORM schema."""
    base_url = os.environ.get("MIGRATED_DATABASE_URL", "").strip() or test_database_url
    suffix = uuid.uuid4().hex[:8]
    names = {kind: f"finance_report_test_nature_{kind}_{suffix}" for kind in ("migrated", "orm")}
    admin = create_async_engine(_url(base_url, "postgres"), isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            for name in names.values():
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
        yield {kind: _url(base_url, name) for kind, name in names.items()}
    finally:
        async with admin.connect() as conn:
            for name in names.values():
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _seed(engine: AsyncEngine) -> None:
    user_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO users (id, email, hashed_password, ai_settings, is_deleted, created_at, updated_at) "
                "VALUES (:id, 'nature@example.com', 'x', '{}', false, now(), now())"
            ),
            {"id": user_id},
        )
        for index, (key, name, code, type_, currency, is_system, bound, *_expected) in enumerate(ROWS):
            account_id = uuid.uuid4()
            await conn.execute(
                text(
                    "INSERT INTO accounts (id, user_id, name, code, type, currency, is_active, is_system, "
                    "description, created_at, updated_at) VALUES (:id, :user_id, :name, :code, :type, :currency, "
                    "true, :is_system, :key, now(), now())"
                ),
                {
                    "id": account_id,
                    "user_id": user_id,
                    "name": name,
                    "code": code,
                    "type": type_,
                    "currency": currency,
                    "is_system": is_system,
                    "key": key,
                },
            )
            if bound:
                await conn.execute(
                    text(
                        "INSERT INTO bank_custody_bindings (id, user_id, institution, account_last4, currency, "
                        "account_id, created_at, updated_at) VALUES (:id, :user_id, 'Bank', :last4, :currency, "
                        ":account_id, now(), now())"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "user_id": user_id,
                        "last4": f"{index:04d}",
                        "currency": currency,
                        "account_id": account_id,
                    },
                )


async def _backfilled(engine: AsyncEngine) -> dict[str, tuple[str | None, str | None]]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT description, nature::text, suggested_nature::text FROM accounts"))
        return {key: (nature, suggested) for key, nature, suggested in rows}


async def _nature_checks(engine: AsyncEngine) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'accounts'::regclass AND contype = 'c' AND conname LIKE '%nature%'"
            )
        )
        return dict(rows.all())


async def test_migration_0086_backfills_only_code_owned_accounts_and_round_trips(scratch: dict[str, str]) -> None:
    url = scratch["migrated"]
    _alembic(url, "upgrade", PREVIOUS)
    engine = create_async_engine(url)
    orm_engine = create_async_engine(scratch["orm"])
    expected = {row[0]: (row[7], row[8]) for row in ROWS}
    try:
        await _seed(engine)

        _alembic(url, "upgrade", REVISION)
        assert await _backfilled(engine) == expected

        _alembic(url, "downgrade", PREVIOUS)
        async with engine.connect() as conn:
            left = await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'accounts' AND column_name LIKE '%nature%' "
                    "UNION ALL SELECT typname FROM pg_type WHERE typname = 'account_nature_enum'"
                )
            )
            assert left.all() == []

        _alembic(url, "upgrade", REVISION)
        assert await _backfilled(engine) == expected
        _alembic(url, "upgrade", "head")

        # `alembic check` compares neither check constraints nor enum labels, so both are compared here.
        async with orm_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        checks = await _nature_checks(engine)
        assert sorted(checks) == ["ck_accounts_nature_matches_type", "ck_accounts_suggested_nature_matches_type"]
        assert checks == await _nature_checks(orm_engine)
        async with engine.connect() as conn:
            labels = await conn.scalar(text("SELECT enum_range(NULL::account_nature_enum)::text[]"))
        assert labels == [nature.value for nature in AccountNature]
    finally:
        await engine.dispose()
        await orm_engine.dispose()


SUGGESTION_PREVIOUS = "0087_user_reporting_standard"
SUGGESTION_REVISION = "0088_statement_nature_guess"

# (key, code, type, nature and suggestion before, after the upgrade, after the downgrade)
#: (key, account name, code, type, link to a statement, before, after the upgrade). The name of the institution of
#: the link is "Bank". The states are (nature, suggested nature). The downgrade changes no row: it cannot tell a
#: suggestion that the upgrade moved from one that nobody ever confirmed.
_OLD = "Created from confirmed statement import "
_CASH, _SUGGESTED_CASH, _BOTH_CASH = ("cash", None), (None, "cash"), ("cash", "cash")
_CARD, _SUGGESTED_CARD = ("credit_card", None), (None, "credit_card")
STATEMENT_ROWS: list[tuple] = [
    # The statement heuristic picked bank or card, so the confirmation becomes a suggestion.
    ("bank", "bank", "AUTO-BANK", "ASSET", None, _CASH, _SUGGESTED_CASH),
    ("card", "card", "AUTO-CARD", "LIABILITY", None, _CARD, _SUGGESTED_CARD),
    # An early confirmation made every statement account an asset without a code, a card statement too.
    (_OLD + "old.pdf", "Bank *1111", None, "ASSET", "binding", _CASH, _SUGGESTED_CASH),
    # The confirm screen picked bank or card with the same heuristic and offers "<institution> account" as the name.
    ("screen_bank", "Bank account", None, "ASSET", "binding", _CASH, _SUGGESTED_CASH),
    ("screen_card", "Bank account", None, "LIABILITY", "statement", _CARD, _SUGGESTED_CARD),
    # What the heuristic cannot have written stays: a person chose it.
    ("relabelled", "relabelled", "AUTO-BANK", "ASSET", None, ("fund", None), ("fund", None)),
    ("loan_on_card_code", "loan", "AUTO-CARD", "LIABILITY", None, ("loan", None), ("loan", None)),
    # Code that knows what it creates, and a person's own account, keep their confirmation.
    ("broker_cash", "broker", "1120", "ASSET", None, _CASH, _CASH),
    ("positions", "positions", "AUTO-ASSET", "ASSET", None, ("listed_security", None), ("listed_security", None)),
    ("own", "own", None, "ASSET", None, _BOTH_CASH, _BOTH_CASH),
    ("renamed", "My savings", None, "ASSET", "binding", _CASH, _CASH),
    ("default name, no statement", "Bank account", None, "ASSET", None, _CASH, _CASH),
    # No statement proves these two, and a suggestion that nobody confirmed stays a suggestion.
    (_OLD + "unbound.pdf", "Bank *2222", None, "ASSET", None, _CASH, _CASH),
    ("never confirmed", "new statement account", "AUTO-BANK", "ASSET", None, _SUGGESTED_CASH, _SUGGESTED_CASH),
    ("never confirmed card", "Bank account", None, "LIABILITY", "statement", _SUGGESTED_CARD, _SUGGESTED_CARD),
]


async def test_migration_0088_turns_what_the_statement_heuristic_confirmed_into_a_suggestion(
    scratch: dict[str, str],
) -> None:
    url = scratch["migrated"]
    _alembic(url, "upgrade", SUGGESTION_PREVIOUS)
    engine = create_async_engine(url)
    try:
        user_id = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, hashed_password, ai_settings, is_deleted, created_at, updated_at) "
                    "VALUES (:id, 'guess@example.com', 'x', '{}', false, now(), now())"
                ),
                {"id": user_id},
            )
            for index, (key, name, code, type_, link, (nature, suggested), *_after) in enumerate(STATEMENT_ROWS):
                account_id = uuid.uuid4()
                await conn.execute(
                    text(
                        "INSERT INTO accounts (id, user_id, name, code, type, currency, is_active, is_system, "
                        "description, nature, suggested_nature, created_at, updated_at) VALUES (:id, :user_id, "
                        ":name, :code, :type, 'SGD', true, false, :key, CAST(:nature AS account_nature_enum), "
                        "CAST(:suggested AS account_nature_enum), now(), now())"
                    ),
                    {
                        "id": account_id,
                        "user_id": user_id,
                        "name": name,
                        "key": key,
                        "code": code,
                        "type": type_,
                        "nature": nature,
                        "suggested": suggested,
                    },
                )
                if link == "binding":
                    await conn.execute(
                        text(
                            "INSERT INTO bank_custody_bindings (id, user_id, institution, account_last4, currency, "
                            "account_id, created_at, updated_at) VALUES (:id, :user_id, 'Bank', :last4, 'SGD', "
                            ":account_id, now(), now())"
                        ),
                        {"id": uuid.uuid4(), "user_id": user_id, "last4": f"{index:04d}", "account_id": account_id},
                    )
                elif link == "statement":
                    await conn.execute(
                        text(
                            "INSERT INTO statement_summaries (id, user_id, file_hash, account_id, institution, "
                            "status, created_at, updated_at) VALUES (:id, :user_id, :file_hash, :account_id, 'Bank', "
                            "'parsed', now(), now())"
                        ),
                        {
                            "id": uuid.uuid4(),
                            "user_id": user_id,
                            "file_hash": f"{index:064d}",
                            "account_id": account_id,
                        },
                    )

        _alembic(url, "upgrade", SUGGESTION_REVISION)
        assert await _backfilled(engine) == {row[0]: row[6] for row in STATEMENT_ROWS}

        _alembic(url, "downgrade", SUGGESTION_PREVIOUS)
        assert await _backfilled(engine) == {row[0]: row[6] for row in STATEMENT_ROWS}

        _alembic(url, "upgrade", SUGGESTION_REVISION)
        assert await _backfilled(engine) == {row[0]: row[6] for row in STATEMENT_ROWS}
    finally:
        await engine.dispose()
