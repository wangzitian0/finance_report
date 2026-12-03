"""Add multi-caliber observation columns to statement_extraction_results (#3302).

Revision ID: 0083_multi_caliber_extraction
Revises: 0082_position_cost_basis
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0083_multi_caliber_extraction"
down_revision: str | None = "0082_position_cost_basis"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "10s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.add_column(
        "statement_extraction_results",
        sa.Column(
            "caliber",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'reconciled'"),
        ),
    )
    op.create_check_constraint(
        "ck_statement_extraction_results_caliber",
        "statement_extraction_results",
        "caliber IN ('header_summary', 'line_items', 'page_checkpoints', 'targeted_page', 'reconciled')",
    )
    op.add_column(
        "statement_extraction_results",
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.add_column(
        "statement_extraction_results",
        sa.Column(
            "page_numbers",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_foreign_key(
        "fk_statement_extraction_results_run",
        "statement_extraction_results",
        "statement_runs",
        ["run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_statement_extraction_results_run_id",
        "statement_extraction_results",
        ["run_id"],
        unique=False,
    )


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.drop_index("ix_statement_extraction_results_run_id", table_name="statement_extraction_results")
    op.drop_constraint("fk_statement_extraction_results_run", "statement_extraction_results", type_="foreignkey")
    op.drop_column("statement_extraction_results", "page_numbers")
    op.drop_column("statement_extraction_results", "run_id")
    op.drop_constraint("ck_statement_extraction_results_caliber", "statement_extraction_results", type_="check")
    op.drop_column("statement_extraction_results", "caliber")
