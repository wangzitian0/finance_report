"""What the pictures of a file say of its rows, and the run that looks at them.

A cheque or a slip that is pictured in the file names the other side of a row. It is kept beside the row, so the row
stays as it was read. The run that looks is of a kind of its own, beside extract and classify.

Downgrade drops the table. The value of the enum stays, as PostgreSQL cannot drop one.

Revision ID: 0092_row_pictures
Revises: 0091_holdings_without_balances
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0092_row_pictures"
down_revision: str | None = "0091_holdings_without_balances"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("ALTER TYPE statement_run_kind_enum ADD VALUE IF NOT EXISTS 'look'")
    op.create_table(
        "row_pictures",
        sa.Column("row_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("party", sa.Text(), nullable=False),
        sa.Column("memo", sa.Text(), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["row_id"], ["source_rows.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("row_id"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table("row_pictures")
