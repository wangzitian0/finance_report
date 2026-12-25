"""Whether a person chose the account of a statement.

The account of a file that prints no number is worked out from all files, and again when one more comes. What a person
chose stays. Nobody knows who chose the accounts of the statements that are stored today, so those stay too.

Revision ID: 0090_account_by_person
Revises: 0089_book_from_rows
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0090_account_by_person"
down_revision: str | None = "0089_book_from_rows"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "statement_summaries",
        sa.Column("account_by_person", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column("statement_summaries", "account_by_person", server_default=sa.false())


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("statement_summaries", "account_by_person")
