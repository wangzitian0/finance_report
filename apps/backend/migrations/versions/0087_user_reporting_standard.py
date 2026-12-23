"""Store the reporting standard that a user chose (#3508).

``users.reporting_standard`` is stored like ``users.base_currency``: one value per user, ``NULL`` until the user
chooses. The column is additive and has no backfill; reporting applies its default to ``NULL``.

Revision ID: 0087_user_reporting_standard
Revises: 0086_account_nature
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0087_user_reporting_standard"
down_revision: str | None = "0086_account_nature"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("users", sa.Column("reporting_standard", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("users", "reporting_standard")
