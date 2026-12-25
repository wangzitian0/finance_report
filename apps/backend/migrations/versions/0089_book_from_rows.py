"""The rows as they were read, which rows are one event, and what each payer is.

The entries that follow from the rows (source type ``book``) are replaced when the rows of the books change, so the
trigger that keeps posted entries lets them go. Entries of every other source type stay as they are.

Revision ID: 0089_book_from_rows
Revises: 0088_statement_nature_guess
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0089_book_from_rows"
down_revision: str | None = "0088_statement_nature_guess"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FUNCTION = "fr_guard_journal_entry_immutability()"
_OLD = "IF OLD.status::text IN ('posted', 'reconciled', 'void') THEN"
_NEW = "IF OLD.source_type::text <> 'book' AND OLD.status::text IN ('posted', 'reconciled', 'void') THEN"


def _replace_in_guard(old: str, new: str) -> None:
    """Change one condition of the stored function and nothing else of it."""
    connection = op.get_bind()
    source = connection.scalar(sa.text(f"SELECT pg_get_functiondef('{_FUNCTION}'::regprocedure)"))
    if source.count(old) != 1:
        raise RuntimeError(f"{_FUNCTION} does not hold the condition that this revision changes")
    connection.exec_driver_sql(source.replace(old, new).replace("%", "%%"))


def _user() -> sa.Column:
    return sa.Column("user_id", postgresql.UUID(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("ALTER TYPE journal_source_type_enum ADD VALUE IF NOT EXISTS 'book'")
    _replace_in_guard(_OLD, _NEW)
    op.create_table(
        "source_rows",
        sa.Column("id", postgresql.UUID(), primary_key=True),
        _user(),
        sa.Column(
            "statement_id",
            postgresql.UUID(),
            sa.ForeignKey("statement_summaries.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "result_id",
            postgresql.UUID(),
            sa.ForeignKey("statement_extraction_results.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("row_date", sa.Date(), nullable=False),
        sa.Column("money_in", sa.Boolean(), nullable=False),
        sa.Column("amount", sa.DECIMAL(18, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("balance_after", sa.DECIMAL(18, 2), nullable=True),
    )
    op.create_index("ix_source_rows_user_id", "source_rows", ["user_id"])
    op.create_index("ix_source_rows_statement_id", "source_rows", ["statement_id"])
    op.create_index("ix_source_rows_result_id", "source_rows", ["result_id"])
    op.create_table(
        "resolutions",
        sa.Column("row_id", postgresql.UUID(), sa.ForeignKey("source_rows.id", ondelete="CASCADE"), primary_key=True),
        _user(),
        sa.Column("event_id", postgresql.UUID(), nullable=False),
        sa.Column("other_event_id", postgresql.UUID(), nullable=True),
    )
    op.create_index("ix_resolutions_user_id", "resolutions", ["user_id"])
    op.create_index("ix_resolutions_event_id", "resolutions", ["event_id"])
    op.create_table(
        "judgements",
        sa.Column("id", postgresql.UUID(), primary_key=True),
        _user(),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("by_person", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "subject", name="uq_judgements_user_subject"),
    )
    op.create_index("ix_judgements_user_id", "judgements", ["user_id"])


def downgrade() -> None:
    # Fails, and changes nothing, while entries of the book exist: without the new source type they have no name.
    op.execute("SET LOCAL lock_timeout = '10s'")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM journal_entries WHERE source_type::text = 'book')")):
        raise RuntimeError("Entries of the book exist. Turn BOOK_FROM_ROWS off and remove them first.")
    op.drop_table("judgements")
    op.drop_table("resolutions")
    op.drop_table("source_rows")
    _replace_in_guard(_NEW, _OLD)
