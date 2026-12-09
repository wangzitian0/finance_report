"""Rewrite legacy owner_epic keys in report_snapshots and remove legacy tag prefixes from atomic_transactions comments (#3354).

Revision ID: 0084_cleanup_owner_epic_and_comments
Revises: 0083_multi_caliber_extraction
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0084_cleanup_owner_epic_and_comments"
down_revision: str | None = "0083_multi_caliber_extraction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "10s"

_NEW_CURRENCY_UNRESOLVED_COMMENT = (
    "True when the ingest boundary could NOT determine the transaction currency "
    "(no statement/account metadata). The currency column then holds a non-authoritative "
    "placeholder and the row MUST NOT be promoted to a JournalLine until a reviewer "
    "specifies the currency. Never silent-default."
)
_NEW_CURRENCY_RESOLVED_BY_COMMENT = "user_id of the reviewer who specified the currency (audit: who)."
_NEW_CURRENCY_RESOLVED_AT_COMMENT = "timestamp the currency was specified by a reviewer (audit: when)."


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.execute(
        sa.text(
            """
            UPDATE report_snapshots
            SET report_data = replace(report_data::text, '"owner_epic"', '"owner_domain"')::jsonb
            WHERE report_type = 'package'
              AND report_data::text LIKE '%"owner_epic"%'
            """
        )
    )
    op.execute(
        sa.text(f"COMMENT ON COLUMN atomic_transactions.currency_unresolved IS '{_NEW_CURRENCY_UNRESOLVED_COMMENT}'")
    )
    op.execute(
        sa.text(f"COMMENT ON COLUMN atomic_transactions.currency_resolved_by IS '{_NEW_CURRENCY_RESOLVED_BY_COMMENT}'")
    )
    op.execute(
        sa.text(f"COMMENT ON COLUMN atomic_transactions.currency_resolved_at IS '{_NEW_CURRENCY_RESOLVED_AT_COMMENT}'")
    )


def downgrade() -> None:
    # Column comments and canonical owner_domain keys remain backward-safe with PR F+ releases.
    pass
