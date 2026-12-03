"""Dormant Expand/Contract Step 1 tombstones for retired Evidence Graph tables (#3320)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint, event
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base
from src.platform.orm.base import TimestampMixin, UserOwnedMixin, UUIDMixin


class _RetiredEvidenceNode(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    """Dormant schema tombstone for retired evidence_nodes (Expand/Contract Step 1)."""

    __tablename__ = "evidence_nodes"
    __table_args__ = (
        UniqueConstraint("user_id", "node_kind", "entity_type", "entity_id", name="uq_evidence_nodes_user_entity"),
        UniqueConstraint("user_id", "id", name="uq_evidence_nodes_user_id"),
        Index("idx_evidence_nodes_user_entity", "user_id", "entity_type", "entity_id"),
        Index("idx_evidence_nodes_user_kind", "user_id", "node_kind"),
    )

    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    node_kind: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    properties: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class _RetiredEvidenceEdge(Base, UUIDMixin, UserOwnedMixin, TimestampMixin):
    """Dormant schema tombstone for retired evidence_edges (Expand/Contract Step 1)."""

    __tablename__ = "evidence_edges"
    __table_args__ = (
        UniqueConstraint("user_id", "from_node_id", "to_node_id", "relation", name="uq_evidence_edges_user_relation"),
        ForeignKeyConstraint(
            ["user_id", "from_node_id"],
            ["evidence_nodes.user_id", "evidence_nodes.id"],
            name="fk_evidence_edges_user_from_node",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["user_id", "to_node_id"],
            ["evidence_nodes.user_id", "evidence_nodes.id"],
            name="fk_evidence_edges_user_to_node",
            ondelete="CASCADE",
        ),
        Index("idx_evidence_edges_user_from", "user_id", "from_node_id"),
        Index("idx_evidence_edges_user_to", "user_id", "to_node_id"),
        Index("idx_evidence_edges_user_relation_from", "user_id", "relation", "from_node_id"),
        Index("idx_evidence_edges_user_relation_to", "user_id", "relation", "to_node_id"),
    )

    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    from_node_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    to_node_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    relation: Mapped[str] = mapped_column(String(100), nullable=False)
    properties: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


def _reject_retired_write(_mapper: object, _connection: object, _target: object) -> None:
    raise RuntimeError(
        "evidence_nodes and evidence_edges are retired; writes are forbidden (Expand/Contract Step 1, #3320)"
    )


for _model in (_RetiredEvidenceNode, _RetiredEvidenceEdge):
    event.listen(_model, "before_insert", _reject_retired_write)
    event.listen(_model, "before_update", _reject_retired_write)
    event.listen(_model, "before_delete", _reject_retired_write)


__all__: list[str] = []
