"""Drop the retired EvidenceNode and EvidenceEdge sidecar tables (#3302 Phase 2B).

Revision ID: 0084_drop_evidence_graph
Revises: 0083_multi_caliber_extraction
Create Date: 2026-12-02

Evidence Graph lineage is now resolved directly as a read-only relational
projection over UploadedDocument, AtomicTransactionSourceDocument,
AtomicTransaction, JournalEntry, JournalLine, and OpeningPosition.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0084_drop_evidence_graph"
down_revision: str | None = "0083_multi_caliber_extraction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "10s"

_EDGE_TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION fr_validate_evidence_edge_tenant_scope()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_from_user_id uuid;
    v_to_user_id uuid;
BEGIN
    SELECT user_id INTO v_from_user_id
    FROM evidence_nodes
    WHERE id = NEW.from_node_id;

    SELECT user_id INTO v_to_user_id
    FROM evidence_nodes
    WHERE id = NEW.to_node_id;

    IF v_from_user_id IS NULL OR v_to_user_id IS NULL THEN
        RETURN NEW;
    END IF;

    IF NEW.user_id <> v_from_user_id OR NEW.user_id <> v_to_user_id THEN
        RAISE EXCEPTION 'evidence edge % cannot connect cross-user endpoints',
            NEW.id
            USING ERRCODE = '23514',
                  CONSTRAINT = 'ck_evidence_edges_same_user_endpoints';
    END IF;

    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_evidence_edges_same_user_endpoints
BEFORE INSERT OR UPDATE ON evidence_edges
FOR EACH ROW EXECUTE FUNCTION fr_validate_evidence_edge_tenant_scope();
"""


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.execute("DROP TRIGGER IF EXISTS trg_evidence_edges_same_user_endpoints ON evidence_edges")
    op.execute("DROP FUNCTION IF EXISTS fr_validate_evidence_edge_tenant_scope()")
    op.execute("DROP TABLE IF EXISTS evidence_edges")
    op.execute("DROP TABLE IF EXISTS evidence_nodes")
    op.execute("SET LOCAL lock_timeout = DEFAULT")


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    op.create_table(
        "evidence_nodes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("node_kind", sa.String(length=50), nullable=False),
        sa.Column("entity_type", sa.String(length=100), nullable=False),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "properties",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("user_id", "node_kind", "entity_type", "entity_id", name="uq_evidence_nodes_user_entity"),
        sa.UniqueConstraint("user_id", "id", name="uq_evidence_nodes_user_id"),
    )
    op.create_index("idx_evidence_nodes_user_entity", "evidence_nodes", ["user_id", "entity_type", "entity_id"])
    op.create_index("idx_evidence_nodes_user_kind", "evidence_nodes", ["user_id", "node_kind"])

    op.create_table(
        "evidence_edges",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_node_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("to_node_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("relation", sa.String(length=100), nullable=False),
        sa.Column(
            "properties",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("user_id", "from_node_id", "to_node_id", "relation", name="uq_evidence_edges_user_relation"),
        sa.ForeignKeyConstraint(
            ["user_id", "from_node_id"],
            ["evidence_nodes.user_id", "evidence_nodes.id"],
            name="fk_evidence_edges_user_from_node",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "to_node_id"],
            ["evidence_nodes.user_id", "evidence_nodes.id"],
            name="fk_evidence_edges_user_to_node",
            ondelete="CASCADE",
        ),
    )
    op.create_index("idx_evidence_edges_user_from", "evidence_edges", ["user_id", "from_node_id"])
    op.create_index("idx_evidence_edges_user_to", "evidence_edges", ["user_id", "to_node_id"])
    op.create_index("idx_evidence_edges_user_relation_from", "evidence_edges", ["user_id", "relation", "from_node_id"])
    op.create_index("idx_evidence_edges_user_relation_to", "evidence_edges", ["user_id", "relation", "to_node_id"])
    op.execute(_EDGE_TRIGGER_SQL)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
