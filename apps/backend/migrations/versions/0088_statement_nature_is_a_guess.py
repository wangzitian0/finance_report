"""Turn the nature that a statement heuristic confirmed back into a suggestion (#3508).

Whether a statement's own account is a bank account (``AUTO-BANK``) or a credit card (``AUTO-CARD``) is a guess,
but revision ``0086_account_nature`` and the statement paths recorded it as confirmed. A guess waits for a person,
so it moves to ``suggested_nature``. An account that carries any other nature is left alone: a person chose it.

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

#: The rows that the heuristic writes, matched on the nature column named in ``{column}``.
_GUESSED = (
    "NOT is_system AND ("
    "(code = 'AUTO-BANK' AND type = 'ASSET' AND {column} = 'cash') OR "
    "(code = 'AUTO-CARD' AND type = 'LIABILITY' AND {column} = 'credit_card'))"
)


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
