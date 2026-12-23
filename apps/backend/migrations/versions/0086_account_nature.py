"""Add the account nature and backfill the accounts that code owns (#3508).

``accounts.nature`` is what an account holds, confirmed by a person or by the code that owns the account.
``accounts.suggested_nature`` is a guess that waits for a person. ``NULL`` means unclassified.

The backfill confirms a nature only where the row carries automation's signature (a system flag, an automation
code, or automation's exact name with its code or without any code) or where a bank statement proved an asset.
A bound liability without the card code, and today's cash keyword rule of the cash-flow statement, only suggest.

Revision ID: 0086_account_nature
Revises: 0084_owner_domain_comments
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0086_account_nature"
down_revision: str | None = "0084_owner_domain_comments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "10s"

# The vocabulary as of this revision. `ledger/base/nature.py` owns it; a later change needs its own revision.
_NATURES_BY_TYPE: dict[str, tuple[str, ...]] = {
    "ASSET": (
        "cash",
        "cash_in_transit",
        "listed_security",
        "fund",
        "restricted_compensation",
        "property",
        "investment_property",
        "retirement_and_insurance",
        "receivable",
        "other_asset",
        "tax_receivable",
    ),
    "LIABILITY": ("credit_card", "loan", "mortgage", "tax_payable", "other_liability"),
    "EQUITY": ("opening_balance", "unexplained_gap", "owner_equity", "valuation_reserve"),
    "INCOME": ("operating_income", "interest_income", "dividend_income", "investment_gain", "fx_gain"),
    "EXPENSE": (
        "operating_expense",
        "interest_expense",
        "investment_fee",
        "withholding_tax",
        "investment_loss",
        "fx_loss",
    ),
}
_NATURES = tuple(nature for natures in _NATURES_BY_TYPE.values() for nature in natures)
_COLUMNS = ("nature", "suggested_nature")

# Accounts that only automation can create: a person cannot set `is_system`.
_SYSTEM_RULES = (
    ("1199", "ASSET", "cash_in_transit"),
    ("3199", "EQUITY", "opening_balance"),
    ("3198", "EQUITY", "unexplained_gap"),
)
# Codes that only automation gives a meaning to.
_AUTOMATION_CODE_RULES = (
    ("AUTO-BANK", "ASSET", "cash"),
    ("AUTO-CARD", "LIABILITY", "credit_card"),
    ("AUTO-ASSET", "ASSET", "listed_security"),
)
# Codes that a person can type too, so the name that automation gives the account has to match as well.
# `{ccy}` in a name stands for the currency of the account.
_CODE_AND_NAME_RULES = (
    ("2210", "Loans Payable ({ccy})", "LIABILITY", "loan"),
    ("1310", "Investments ({ccy})", "ASSET", "listed_security"),
    ("1210", "Brokerage Investments ({ccy})", "ASSET", "listed_security"),
    ("1120", "Brokerage Cash ({ccy})", "ASSET", "cash"),
    ("4210", "Dividend Income ({ccy})", "INCOME", "dividend_income"),
    ("4310", "Realized Capital Gains ({ccy})", "INCOME", "investment_gain"),
    ("5240", "Dividend Withholding Tax ({ccy})", "EXPENSE", "withholding_tax"),
    ("4320", "Realized FX Gain", "INCOME", "fx_gain"),
    ("4210", "Realized FX Gain", "INCOME", "fx_gain"),  # rows written before the gain had its own code
    ("5310", "Realized FX Loss", "EXPENSE", "fx_loss"),
)
# Accounts that automation creates by name only, without a code: the transaction categories,
# the rounding difference and the revaluation reserve. The name and the type both have to match.
_NAME_ONLY_RULES = (
    ("Income - Salary", "INCOME", "operating_income"),
    ("Income - Interest", "INCOME", "interest_income"),
    ("Income - Investment", "INCOME", "investment_gain"),
    ("Income - Refunds", "INCOME", "operating_income"),
    ("Income - Other", "INCOME", "operating_income"),
    ("Expense - Dining", "EXPENSE", "operating_expense"),
    ("Expense - Groceries", "EXPENSE", "operating_expense"),
    ("Expense - Transport", "EXPENSE", "operating_expense"),
    ("Expense - Housing", "EXPENSE", "operating_expense"),
    ("Expense - Utilities", "EXPENSE", "operating_expense"),
    ("Expense - Shopping", "EXPENSE", "operating_expense"),
    ("Expense - Healthcare", "EXPENSE", "operating_expense"),
    ("Expense - Entertainment", "EXPENSE", "operating_expense"),
    ("Expense - Travel", "EXPENSE", "operating_expense"),
    ("Expense - Education", "EXPENSE", "operating_expense"),
    ("Expense - Insurance", "EXPENSE", "operating_expense"),
    ("Expense - Fees", "EXPENSE", "operating_expense"),
    ("Expense - Other", "EXPENSE", "operating_expense"),
    ("BankRoundingDifference", "INCOME", "operating_income"),
    ("BankRoundingDifference", "EXPENSE", "operating_expense"),
    ("Valuation Adjustment Reserve", "EQUITY", "valuation_reserve"),
)
# `reporting/extension/cash_flow.py::_select_cash_account_ids` as of this revision.
_NON_CASH_ASSET_CODES = ("1210", "1300", "1310", "AUTO-ASSET")
_CASH_CODE_PREFIXES = ("100", "101", "102", "CASH", "BANK")
_CASH_NAME_KEYWORDS = ("cash", "bank", "checking", "savings", "money market", "petty cash")


def _quoted(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _nature_fits_type(column: str) -> str:
    by_type = " OR ".join(
        f"(type = '{account_type}' AND {column} IN ({_quoted(natures)}))"
        for account_type, natures in _NATURES_BY_TYPE.items()
    )
    return f"{column} IS NULL OR {by_type}"


def _confirm(nature: str, account_type: str, where: str, **parameters: str) -> None:
    op.execute(
        sa.text(
            "UPDATE accounts SET nature = CAST(:nature AS account_nature_enum) "
            f"WHERE nature IS NULL AND type = CAST(:account_type AS account_type_enum) AND {where}"
        ).bindparams(nature=nature, account_type=account_type, **parameters)
    )


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    postgresql.ENUM(*_NATURES, name="account_nature_enum").create(op.get_bind(), checkfirst=True)
    for column in _COLUMNS:
        op.add_column(
            "accounts",
            sa.Column(column, postgresql.ENUM(name="account_nature_enum", create_type=False), nullable=True),
        )
    for code, account_type, nature in _SYSTEM_RULES:
        _confirm(nature, account_type, "is_system AND code = :code", code=code)
    for code, account_type, nature in _AUTOMATION_CODE_RULES:
        _confirm(nature, account_type, "NOT is_system AND code = :code", code=code)
    for code, name, account_type, nature in _CODE_AND_NAME_RULES:
        prefix, currency, suffix = name.partition("{ccy}")
        if currency:
            where = "NOT is_system AND code = :code AND name = :prefix || currency || :suffix"
            _confirm(nature, account_type, where, code=code, prefix=prefix, suffix=suffix)
        else:
            _confirm(nature, account_type, "NOT is_system AND code = :code AND name = :name", code=code, name=name)

    for name, account_type, nature in _NAME_ONLY_RULES:
        _confirm(nature, account_type, "NOT is_system AND code IS NULL AND name = :name", name=name)

    # A statement of a bank account or a card is bound to the account. A securities code contradicts that.
    bound = (
        "NOT is_system "
        "AND EXISTS (SELECT 1 FROM bank_custody_bindings b "
        "WHERE b.account_id = accounts.id AND b.user_id = accounts.user_id) "
        f"AND (code IS NULL OR upper(btrim(code)) NOT IN ({_quoted(_NON_CASH_ASSET_CODES)}))"
    )
    _confirm("cash", "ASSET", bound)
    # A bound liability can be a card or a loan. Only the card code (above) proves a card; a person says the rest.
    op.execute(
        sa.text(
            "UPDATE accounts SET suggested_nature = 'credit_card' "
            f"WHERE nature IS NULL AND type = 'LIABILITY' AND {bound}"
        )
    )

    cash_code = "upper(btrim(coalesce(code, ''), E' \\t\\n\\r\\f\\v'))"
    looks_like_cash = " OR ".join(
        [
            "coalesce(code = 'AUTO-BANK', false)",
            *(f"starts_with({cash_code}, '{prefix}')" for prefix in _CASH_CODE_PREFIXES),
            *(f"strpos(lower(name), '{keyword}') > 0" for keyword in _CASH_NAME_KEYWORDS),
        ]
    )
    op.execute(
        sa.text(
            "UPDATE accounts SET suggested_nature = 'cash' "
            "WHERE nature IS NULL AND type = 'ASSET' "
            f"AND {cash_code} NOT IN ({_quoted(_NON_CASH_ASSET_CODES)}) "
            f"AND ({looks_like_cash})"
        )
    )
    for column in _COLUMNS:
        op.create_check_constraint(f"ck_accounts_{column}_matches_type", "accounts", _nature_fits_type(column))


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    for column in _COLUMNS:
        op.drop_constraint(f"ck_accounts_{column}_matches_type", "accounts", type_="check")
        op.drop_column("accounts", column)
    postgresql.ENUM(name="account_nature_enum").drop(op.get_bind(), checkfirst=True)
