"""Let a voided journal entry's decision authorize a new entry.

The unique constraint covered void entries too, so entering a voided fact again failed with a
unique violation. Uniqueness now covers live (not void) entries only.

Revision ID: 0085_live_anchor_unique
Revises: 0084_owner_domain_comments
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0085_live_anchor_unique"
down_revision: str | None = "0084_owner_domain_comments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "10s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    # Dropping the constraint needs this lock. Taking it first avoids a lock upgrade, which can deadlock.
    op.execute("LOCK TABLE journal_entries IN ACCESS EXCLUSIVE MODE")
    op.create_index(
        "uq_journal_entries_live_decision_anchor",
        "journal_entries",
        ["decision_anchor_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'void'"),
    )
    op.create_index("ix_journal_entries_decision_anchor_id", "journal_entries", ["decision_anchor_id"])
    op.drop_constraint("uq_journal_entries_decision_anchor", "journal_entries", type_="unique")


def downgrade() -> None:
    # Fails, and changes nothing, once a void entry shares its decision with a newer entry.
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.execute("LOCK TABLE journal_entries IN ACCESS EXCLUSIVE MODE")
    op.create_unique_constraint("uq_journal_entries_decision_anchor", "journal_entries", ["decision_anchor_id"])
    op.drop_index("ix_journal_entries_decision_anchor_id", table_name="journal_entries")
    op.drop_index("uq_journal_entries_live_decision_anchor", table_name="journal_entries")
