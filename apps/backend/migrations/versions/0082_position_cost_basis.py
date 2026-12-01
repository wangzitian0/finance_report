"""Add nullable cost_basis and unit_cost columns to atomic_positions (#2920).

Revision ID: 0082_position_cost_basis
Revises: 0081_drop_llm_provider_layer
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0082_position_cost_basis"
down_revision: str | None = "0081_drop_llm_provider_layer"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "10s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.add_column(
        "atomic_positions",
        sa.Column(
            "cost_basis",
            sa.Numeric(precision=18, scale=2),
            nullable=True,
            comment="Total cost basis in asset currency when stated by source",
        ),
    )
    op.add_column(
        "atomic_positions",
        sa.Column(
            "unit_cost",
            sa.Numeric(precision=18, scale=6),
            nullable=True,
            comment="Per-unit cost basis in asset currency when stated by source",
        ),
    )


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.drop_column("atomic_positions", "unit_cost")
    op.drop_column("atomic_positions", "cost_basis")
