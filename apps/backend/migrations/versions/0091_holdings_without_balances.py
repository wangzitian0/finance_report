"""A statement can be approved without balances.

A file that lists holdings states what is held. A balance it prints is booked only where it is cash, so such a
file may have none. Who is asked for balances before approval is for the application to decide.

Downgrade puts the old check back. An approved statement without both balances cannot stay approved under it,
so it goes back to review, and its entries follow at the next rebuild of the books.

Revision ID: 0091_holdings_without_balances
Revises: 0090_account_by_person
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0091_holdings_without_balances"
down_revision: str | None = "0090_account_by_person"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAME = "ck_statement_summaries_approved_complete"
_IDENTIFIED = (
    "account_id IS NOT NULL AND "
    "NULLIF(BTRIM(currency), '') IS NOT NULL AND "
    "period_start IS NOT NULL AND "
    "period_end IS NOT NULL"
)
_BALANCES = "opening_balance IS NOT NULL AND closing_balance IS NOT NULL"


def _replace(condition: str) -> None:
    op.drop_constraint(_NAME, "statement_summaries", type_="check")
    op.create_check_constraint(_NAME, "statement_summaries", f"status::text != 'approved' OR ({condition})")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _replace(_IDENTIFIED)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "UPDATE statement_summaries SET status = 'parsed', stage1_status = 'pending_review' "
        f"WHERE status::text = 'approved' AND NOT ({_BALANCES})"
    )
    _replace(f"{_IDENTIFIED} AND {_BALANCES}")
