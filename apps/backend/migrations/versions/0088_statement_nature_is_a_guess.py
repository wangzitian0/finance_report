"""Turn the nature that a statement heuristic confirmed back into a suggestion (#3508).

Whether a statement's own account is a bank account or a credit card is a guess, but revision
``0086_account_nature`` and the statement paths recorded it as confirmed. A guess waits for a person, so it moves
to ``suggested_nature``. An account that carries any other nature is left alone: a person chose it.

Three kinds of row hold such a guess:

- the accounts of the automation codes ``AUTO-BANK`` and ``AUTO-CARD``;
- accounts without a code that an early confirmation created from a statement. It made each one an asset without
  asking, a card statement too, and ``0086_account_nature`` confirmed the bound ones as cash;
- accounts that the confirm screen created under the name it offers, "<institution> account". The screen picked
  bank or card with the same heuristic.

An account without a code that carries another name stays confirmed: nothing on the row tells whether the screen
or a person made it.

Revision ID: 0088_statement_nature_guess
Revises: 0087_user_reporting_standard
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0088_statement_nature_guess"
down_revision: str | None = "0087_user_reporting_standard"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: A row of the current nature pair: an asset that is cash, or a liability that is a credit card.
_BANK_OR_CARD = "(type = 'ASSET' AND {column} = 'cash') OR (type = 'LIABILITY' AND {column} = 'credit_card')"
_AUTOMATION_CODE = (
    "(code = 'AUTO-BANK' AND type = 'ASSET' AND {column} = 'cash') OR "
    "(code = 'AUTO-CARD' AND type = 'LIABILITY' AND {column} = 'credit_card')"
)
_EARLY_CONFIRMATION = (
    "code IS NULL AND type = 'ASSET' AND {column} = 'cash' "
    "AND starts_with(description, 'Created from confirmed statement import ') "
    "AND EXISTS (SELECT 1 FROM bank_custody_bindings b "
    "WHERE b.account_id = accounts.id AND b.user_id = accounts.user_id)"
)
_CONFIRM_SCREEN = (
    f"code IS NULL AND ({_BANK_OR_CARD}) AND ("
    "EXISTS (SELECT 1 FROM bank_custody_bindings b WHERE b.account_id = accounts.id "
    "AND b.user_id = accounts.user_id AND accounts.name = btrim(b.institution) || ' account') OR "
    "EXISTS (SELECT 1 FROM statement_summaries s WHERE s.account_id = accounts.id "
    "AND s.user_id = accounts.user_id AND accounts.name = btrim(s.institution) || ' account'))"
)
#: The rows that a heuristic wrote, matched on the nature column named in ``{column}``.
_GUESSED = f"NOT is_system AND (({_AUTOMATION_CODE}) OR ({_EARLY_CONFIRMATION}) OR ({_CONFIRM_SCREEN}))"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"UPDATE accounts SET suggested_nature = nature, nature = NULL WHERE {_GUESSED.format(column='nature')}")


def downgrade() -> None:
    """Confirm the guesses again, as the previous release records them."""
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "UPDATE accounts SET nature = suggested_nature "
        f"WHERE nature IS NULL AND {_GUESSED.format(column='suggested_nature')}"
    )
